# ZK-AI

> **只想赶紧用起来？直接看 👉 [使用手册.md](使用手册.md)** —— 三步上手：双击启动 → 改配置 → 调用。
> 本文档讲的是**为什么这么设计**以及完整参考，不需要从头读完才能用。

**个人 AI Gateway / Model Router** — 把 OpenAI、Anthropic、Gemini、OpenRouter、Ollama
和任意 OpenAI 兼容端点收拢成**一个** OpenAI 兼容接口，自带多 Key 池、错误分类驱动的
重试与故障转移、可解释的能力路由、用量统计。

客户端永远只认一个 `base_url` 和一组稳定的别名（`zk-coding` / `zk-reasoning` /
`zk-cheap` …），背后换模型、换供应商、换 Key 都不需要改一行调用代码。

```
                  ┌──────────────────────────────────────────────┐
  OpenAI SDK ──▶  │  /v1/chat/completions   /v1/responses        │
  Claude Code──▶  │  /v1/messages (Anthropic)  /v1/models        │
  LangChain  ──▶  │  /health                                     │
  curl       ──▶  │  /admin/*   (运维面)                          │
                  └───────────────────┬──────────────────────────┘
                                      │  Model Alias 解析
                                      ▼
                  ┌──────────────────────────────────────────────┐
                  │  Capability Router   (可解释加权打分 + 硬门槛) │
                  └───────────────────┬──────────────────────────┘
                                      │  有序候选 (deployment)
                                      ▼
                  ┌──────────────────────────────────────────────┐
                  │  Scheduler  重试 / 轮换 / 冷却 / 故障转移      │
                  │  ← Error Classifier 决定每一步往哪走          │
                  └───────────────────┬──────────────────────────┘
                                      │
      ┌───────────────┬───────────────┼───────────────┬───────────────┐
      ▼               ▼               ▼               ▼               ▼
   OpenAI         Anthropic        Gemini        OpenRouter       Ollama
                    + 任意 OpenAI 兼容端点（商汤日日新 / NVIDIA NIM / Kimi…）
   (Key Pool: HEALTHY / COOLDOWN / UNHEALTHY / DISABLED)
```

> **想直接接你自己的 Key？** 跳到 [§3.5 接入真实供应商](#35-接入真实供应商商汤日日新--nvidia--kimi)，
> 两份配置模板复制即用（商汤日日新一把 Key 调 Kimi K3 + NVIDIA NIM + Kimi 官方兜底）。

---

## 目录

- [1. 核心特性](#1-核心特性)
- [2. 快速开始](#2-快速开始)
- [3. 离线端到端验证（零真实花费）](#3-离线端到端验证零真实花费)
- [3.5 接入真实供应商（商汤日日新 / NVIDIA / Kimi）](#35-接入真实供应商商汤日日新--nvidia--kimi)
- [3.6 在本地客户端里调用（ZCode / Claude Code / OpenAI SDK）](#36-在本地客户端里调用zcode--claude-code--任意-openai-sdk)
- [4. 架构分层](#4-架构分层)
- [5. 目录结构](#5-目录结构)
- [6. 配置](#6-配置)
- [7. 供应商与已验证的协议细节](#7-供应商与已验证的协议细节)
- [8. 模型别名](#8-模型别名)
- [9. 能力路由](#9-能力路由)
- [10. Key 池与状态机](#10-key-池与状态机)
- [11. 错误分类决策矩阵](#11-错误分类决策矩阵)
- [12. 重试、退避与故障转移](#12-重试退避与故障转移)
- [13. API 参考](#13-api-参考)
- [13.3 ZK-Agent 任务台（/ui/agent）](#133-zk-agent-任务台uiagent)
- [14. 流式输出](#14-流式输出)
- [15. 健康检查](#15-健康检查)
- [16. 数据库](#16-数据库)
- [17. 日志与安全](#17-日志与安全)
- [18. 测试](#18-测试)
- [19. Docker](#19-docker)
- [20. 开发约定](#20-开发约定)
- [21. 已知限制与后续计划](#21-已知限制与后续计划)

---

## 1. 核心特性

| 能力 | 说明 |
|---|---|
| **OpenAI 兼容** | `/v1/chat/completions`、`/v1/responses`、`/v1/models`、`/health`。请求体接受任意 OpenAI SDK 会发送的参数，未知参数**记录而非静默丢弃**。 |
| **Anthropic 兼容** | `/v1/messages`（+ `count_tokens`）：Claude Code 等 `ANTHROPIC_BASE_URL` 型客户端直连，流式块必闭合（见 §3.6.2）。 |
| **四层抽象** | Provider → Deployment → Model → Credential。一个模型可以有多个 Deployment（多供应商/多区域），失败自动切换。 |
| **Key Pool** | 显式状态机 `HEALTHY / COOLDOWN / UNHEALTHY / DISABLED`，5 种轮换策略，`threading.RLock` 保证选择原子性。 |
| **错误分类驱动** | 26 种错误原因 → `retryable / switch_credential / switch_provider / cooldown`。400/413 **绝不**轮换 Key；401 → UNHEALTHY；429 → 分钟限流指数冷却 / 额度耗尽长休；529 → deployment 冷却 + 故障转移。 |
| **Web 控制台** | 浏览器打开 `http://127.0.0.1:8317/ui`：总览 / 凭据池（冷却倒计时+一键解禁）/ 请求日志筛选+attempt 明细 / 用量统计 / 路由预览。同源零外部依赖（CSS/JS 拆为 `/ui/console.*` 由网关提供），数据走鉴权的 `/admin/*`。 |
| **ZK-Agent 任务台** | `http://127.0.0.1:8317/ui/agent`：浏览器里的批量任务跑批器——思考→调工具（读/搜/写文件、跑命令）循环，写与执行按权限档走（默认档界内写文件免批、命令仍批准），路径锁在工作区，并发熔断（见 §13.3）。 |
| **有界重试** | 指数退避 + 抖动，`max_total_attempts` 是硬顶，结构上不可能死循环。 |
| **可解释路由** | 8 个能力维度加权打分 + 硬门槛，每个响应都带 `zk_ai.routing_reason` 与逐维度得分。 |
| **别名热更新** | `POST /admin/aliases` 运行时改线，客户端零感知。 |
| **流式** | 纯 `data:` + `data: [DONE]`，OpenAI SDK 直接可用；路由元数据走 SSE **注释行**，不污染 chunk 流。 |
| **零秘密泄漏** | Key 只从环境变量解析；日志、数据库、admin API 一律脱敏。 |
| **可审计** | SQLite/SQLAlchemy 2.x 落库：requests、request_attempts、usage_records、health_checks。 |
| **积分消耗器**（2026-10-27 起**已停用**） | `scripts/burn_sensenova.py` 后台常驻烧商汤 flash-lite 专属池积分（曾按 1:1 折算成 kimi-k3 可用积分）；积分池感知预算熔断，绝不溢出扣到通用池。**商汤 2026-10-27 下线消费返赠后前提消失**，已设 `config/burner.yaml` 的 `disabled: true` 灰色停用——配置与控制台「🔥 积分消耗器」页都保留，恢复只需改回 `false`（先核实返赠是否回来）。内部机制见 `docs/消耗器内部机制.md`。 |

---

## 2. 快速开始

需要 **Python ≥ 3.12**（推荐用 [uv](https://github.com/astral-sh/uv) 管理）。

```bash
git clone <your-repo> zk-ai && cd zk-ai

# 安装依赖（uv 会自动下载 Python 3.12+，无需单独装 Python）
uv sync

# 要跑门禁/测试再加 dev 依赖（pytest/ruff/mypy 在 optional-dependencies 里）
uv sync --extra dev

# 启动（Windows 双击 scripts\start_gateway.cmd 也行，端口作参数传入）
scripts\start_gateway.cmd 9000
```

**首次启动会替你做三件事**，不用再手动准备：

1. `.env` 和 `config/*.yaml` 不存在时，从同目录的 `.example` 模板复制一份
   （都是 gitignore 的本地文件），然后列出还差哪些值没填
2. 数据库建表（`scripts/init_db.py` 只在你要 `--reset` / `--show` 时才用）
3. 网关就绪后**自动打开浏览器**进入控制台，并带上 `.env` 里的
   `ZKAI_ADMIN_TOKEN`——不必再去令牌框里粘贴

想全程手动也可以，结果完全一致：

```bash
cp config/config.example.yaml  config/config.yaml
cp config/providers.example.yaml config/providers.yaml
cp config/models.example.yaml   config/models.yaml
cp .env.example .env          # 填入真实 Key（.env 已被 .gitignore 忽略）

uv run uvicorn app.main:app --host 0.0.0.0 --port 8317
```

> `config.yaml` / `providers.yaml` / `models.yaml` 缺省时会自动回退到同目录的
> `*.example.yaml`，所以未配置也能启动（只是没有可用凭据）。

进控制台后，首页的 **「⚠️ 需要处理」** 面板会把配置层面的问题一次列清——
哪个供应商没配 Key、哪个 Key 的环境变量是空的、哪个供应商一个模型都没挂，
每行右边就是对应的修复入口，照着点完即可，不用猜哪个供应商坏了。

调用：

```bash
curl -s http://127.0.0.1:8317/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{
        "model": "zk-coding",
        "messages": [{"role": "user", "content": "用 Python 写一个快速排序"}]
      }'
```

> Windows 上如果 `curl` 不在 PATH（Git Bash 环境常见），改用系统自带的 `curl.exe`，
> 本文所有 `curl` 示例都等价可用。
>
> 若本机设置了 `HTTP_PROXY` / `HTTPS_PROXY`，访问本地端口前先
> `export NO_PROXY=127.0.0.1,localhost`，否则请求会被代理拦走，拿到的是 502 而不是网关响应。

Python / OpenAI SDK 直接指向本网关即可，**不需要任何改动**：

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8317/v1", api_key="unused")

resp = client.chat.completions.create(
    model="zk-coding",                       # 稳定的别名，不是真实模型名
    messages=[{"role": "user", "content": "你好"}],
)
print(resp.choices[0].message.content)
```

---

## 3. 离线端到端验证（零真实花费）

仓库自带一个**无依赖的 mock 上游**和故障注入能力，可以在不消耗任何真实配额的前提下
验证整条链路（路由 → 重试 → 轮换 → 冷却 → 故障转移 → 落库）：

```bash
# 终端 1：mock 上游（支持 fail-400/401/429/500/503/529、slow、broken 注入）
python scripts/mock_upstream.py --port 8099

# 终端 2：网关（config/providers.yaml 已指向 mock，3 个 Key）
MOCK_KEY_01=mock-key-1 MOCK_KEY_02=mock-key-2 MOCK_KEY_03=mock-key-3 \
  python -m uvicorn app.main:app --host 127.0.0.1 --port 8317

# 终端 3：17 项端到端断言
python scripts/smoke_test.py
```

实测输出：

```
[PASS] GET /health  -- 200 status=healthy db=True
[PASS] GET /v1/models  -- 16 entries, 11 aliases
[PASS] POST /v1/chat/completions (model=zk-coding)  -- 200 provider=mock model=mock-smart attempt=1
[PASS] routing metadata is attached  -- fallback_used=False
[PASS] capability router picked the coding model  -- resolved_model=mock-smart
[PASS] streaming returns SSE  -- 200 text/event-stream; charset=utf-8
[PASS] SSE shape (chunks + [DONE] + routing comment)  -- 13 chunks, 1 comment(s), done=True
[PASS] upstream 400 is mirrored to the client  -- 400 type=invalid_request_error
[PASS] 400 does NOT rotate keys (no credential penalised)  -- failure_count 0 -> 0
[PASS] 429 upstream exhausts keys and returns 429 (not 401)  -- 429 type=rate_limit_error
[PASS] throttled keys entered COOLDOWN (rotation happened)  -- cooldown=['mock-01','mock-02','mock-03']
[PASS] GET /admin/router/preview  -- 200 order=mock-smart strategy=capability
[PASS] GET /admin/stats  -- 200 keys=3 requests=5
[PASS] admin requires a valid token  -- 401
[PASS] GET /admin/health  -- 200 providers_available=0
[PASS] requests are persisted with the right statuses  -- 4 recent rows, statuses=['error', 'success']
[PASS] GET /admin/models  -- 200 models=5

17/17 checks passed
```

> 若机器上设置了 `HTTP_PROXY`，请让 localhost 绕过代理：
> `NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost`。

---

## 3.6 在本地客户端里调用（ZCode / Claude Code / ChatGPT 桌面版 / 任意 OpenAI SDK）

网关起来之后，客户端只需要一个 `base_url` 和一个 API Key（网关**不校验**客户端凭据，
填任意非空串即可——真正的密钥由网关按凭据池轮换）。

| 客户端 | 填什么 |
|---|---|
| OpenAI SDK / LangChain | `base_url="http://127.0.0.1:8317/v1"`，`api_key="任意非空"` |
| curl | `http://127.0.0.1:8317/v1/chat/completions` |
| ZCode（`D:\ZCode\ZCode.exe`） | 见下方一键脚本；`kind: openai-compatible` |
| Claude Code | ⚠ 见下方「关于 Anthropic 协议」 |
| ChatGPT / Codex 桌面版 | 控制台「🤖 ChatGPT」面板维护 `~/.codex/config.toml`，见 §3.6.3 |

### 3.6.1 ZCode

ZCode 的 provider 存在 `~/.zcode/v2/config.json` 的 `provider` 键下，支持
`kind: "openai-compatible"` 的自定义端点，所以可以**直接指向 ZK-AI**：

```bash
# 预览将要写入的内容（不落盘）
python scripts/setup_zcode.py

# 实际写入（会自动备份 config.json）
python scripts/setup_zcode.py --apply

# 后悔了：只移除本脚本加的 provider，其余原样保留
python scripts/setup_zcode.py --remove
```

脚本会注册一个名为 **ZK-AI Gateway** 的 provider，暴露 8 个别名
（`zk-auto` / `zk-lite` / `zk-coding` / `zk-reasoning` / `zk-vision` /
`zk-long` / `zk-fast` / `zk-cheap`）。写完**重启 ZCode**，在模型选择器里选
`ZK-AI Gateway → zk-*` 即可。

这样做的好处：ZCode 里切模型只改别名，背后是商汤 / NVIDIA / 魔搭哪一家、
哪把 Key，ZCode 完全不用知道；某家挂了网关自动转移。

### 3.6.2 Anthropic 协议（Claude Code / Cline 等）

ZK-AI 提供**原生 Anthropic Messages 端点** `POST /v1/messages`
（以及 `POST /v1/messages/count_tokens` 估算版）。`ANTHROPIC_BASE_URL`
可以直接指向 ZK-AI（或经 CC Switch 的 anthropic 直通模式），请求会被翻译成
内部 OpenAI 形态走同一条路由/密钥池/记账链路。

行为要点：

* 流式严格遵循 Anthropic 事件语法——每个 `content_block_start` 必有配对的
  `content_block_stop`，最后 `message_delta` + `message_stop`。（背景：CC Switch
  的 `openai_chat` 翻译层曾因缺失 `content_block_stop` 导致 Claude Code
  收到空回复，2026-09-13 定位；因此网关原生实现时把"块必闭合"作为不变式。）
* 模型名兜底：客户端发来的 `claude-*` 模型 id（含 `[1M]` 后缀）统一路由到
  `ZKAI_ANTHROPIC_DEFAULT_MODEL`（默认 `zk-auto`）；`zk-*` 别名与真实模型名
  原样透传。
* `reasoning_content` 增量映射为 `thinking` 块（`ZKAI_STRIP_REASONING=true`
  时按 §18 同一开关隐藏）；错误返回 Anthropic 包络
  `{"type":"error","error":{...}}`。
* 鉴权与 `/v1/chat/completions` 一致（`ZKAI_API_TOKEN`），额外接受
  Anthropic 风格的 `x-api-key` 头。

### 3.6.3 ChatGPT / Codex 桌面版（配置修改 + 换机自动配置）

`~/.codex/config.toml` 归 ChatGPT app 自己所有（mcp_servers / plugins / projects /
桌面偏好全在里面），所以网关**只做外科手术式 patch**：控制台「🤖 ChatGPT」面板
（`GET/PUT/POST /admin/chatgpt*`）能改的全部内容——

| 配置项 | 说明 |
|---|---|
| `model` / 官方模型名 | 桌面版发的模型名；别名 `zk-auto` 或具体模型名 |
| `model_provider` + `[model_providers.*]` | provider 表名、显示名、`base_url`、`wire_api`（responses/chat）、`env_key` |
| `model_reasoning_effort` | minimal / low / medium / high / max / 不写 |
| 接入方式 | `zk-ai`（走网关）/ `official`（一键切回官方：删 `model_provider` 行，表保留随时切回） |

要点：

- **期望配置 = `config/chatgpt.yaml`**（gitignore，模板 `config/chatgpt.example.yaml`）。
  控制台「保存并写入」先存这份文件、再 patch 本机 config.toml（写前自动
  `config.toml.bak-时间戳`，app 段落字节级保留，无变更不写）。
  **auth.json 永不写入**——桌面版从 `env_key` 指向的环境变量取 Key。
- **模型必须是网关真有的名字**：`model` 只能是网关配置里的别名（`zk-auto` /
  `zk-k3` / `zk-vision`）或具体模型名——控制台保存前会校验，不在清单里的值
  直接 400 并列出可用项（写进去桌面版每条消息都会 404）。万一客户端还是发错
  了名字，网关的 404 文案会带上相近可用名（前缀 + 模糊匹配），能自己改对。
- **`ZKAI_CODEX_HOME` 环境变量**可覆盖 `~/.codex` 的位置（多开用户 / 测试隔离用）；
  不设就是标准的 `~/.codex`。
- **桌面版的 Key 只认用户级环境变量**：`env_key` 指向的变量必须存在于 Windows 用户级
  环境（HKCU\Environment）——桌面版从 explorer 启动，读不到 shell 变量也读不到 `.env`。
  控制台状态条实时显示「可见 / 读不到 / 与网关令牌不一致」，一键修复点
  「🔧 同步令牌到用户环境变量」（`POST /admin/chatgpt/sync-env`）。
  改完必须**重启桌面版**（含托盘退出）才生效。桌面版报
  `Missing environment variable: ZKAI_API_TOKEN` 就是这个变量没配。
- **换机后需手工配**：一键换机 Skill 只搬文件，不碰 `~/.codex/config.toml` 和用户级
  环境变量。导入后两件事要做（`.migrate/manifest.toml` 有标注）：① 控制台「🤖 ChatGPT」
  面板点「保存并写入」把 `config/chatgpt.yaml` 写进 config.toml；② `setx ZKAI_API_TOKEN
  "<与 .env 同值>"` 或用面板的「🔧 同步令牌」。装好 app、做完这两步，打开即用。
- **热切换不用改文件**：桌面版本来就发 `model = "zk-auto"`，控制台把目标模型提到
  `zk-auto` 链首（下一条消息生效，不用重启 app）；`zk-auto` 是能力分排序，切换会顺手
  置 `pin_first` 才能盖过分数。
- 模型选择器：这个版本的桌面版没有模型下拉，模型只由 config 的 `model = ...` 决定。

---

### 3.6.4 服务器部署（公网入口 / 三种调用形态）

网关也可以固化在服务器上（腾讯云 2C2G，`/opt/zkai` 是 git 检出，同步 = push 后
在服务器上 `git fetch` + `git reset --hard`；`deploy-server/` 里的部署文件按需手工
安装，不会自动覆盖服务器上改过的配置）。**客户端要抄的地址由谁决定**是这里的核心问题：网关只听得到自己的
`host:port`，看不到 Caddy 加的 `/zkai` 前缀——用 `host:port` 猜出来的公网地址
打不开，而运营者会把它抄给客户端。所以必须显式配置：

```bash
# .env 或 config/config.yaml 的 deploy 段
ZKAI_PUBLIC_BASE_URL=https://<服务器地址>/zkai
```

留空 = 本机部署，回落到 `http://<ZKAI_HOST>:<ZKAI_PORT>`；配了 = 远程，控制台
「🌐 客户端接入」面板按公网地址生成各客户端片段，并**把「写入本机
config.toml」整块隐藏**（那是服务器的文件系统，不是打开控制台那台电脑的）。

| 入口 | base_url | 说明 |
|---|---|---|
| 本机回环 | `http://127.0.0.1:8317/v1` | 网关与客户端同一台机器；可写 `~/.codex/config.toml` |
| 服务器回环 | `http://127.0.0.1:8318/v1` | SSH 进服务器后本地调用（`sq` / `tandian` 走这条，不过 Caddy、不耗公网带宽） |
| 公网 | `https://<服务器地址>/zkai/v1` | 任何地方；必须带 `Bearer <ZKAI_API_TOKEN>` |

要点：

- **token 从 `/etc/zkai.env` 的 `ZKAI_API_TOKEN` 取**（与本地 `.env` 同一份值）；
  客户端侧任意非空即可，真正的凭据在服务端按供应商轮换。
- **`-TimeoutSec 420`**（PowerShell）：网关单次上游最坏 300s，且同一请求内会沿
  候选链重试；默认 100s 的客户端会把一次还在正常跑的慢请求自己掐断。
- **`/health` 暴露 `deploy` 块**（`is_remote` / `public_base_url` / `client_base_url` /
  `burner_log_path` / `burner_state_path` / `config_dir`），控制台状态行与接入面板
  都按它分流——单一事实来源，不在两处各判一次。
- **消耗器日志走 `/admin/burner/log/stream`（SSE）**：Caddy 的 `/admin/*` 四个
  认证分支都已配 `flush_interval -1`，漏一个该路径下的 SSE 就会被缓冲成一次性
  返回。EventSource 断了指数退避重连，两次不成自动降级成 2 秒轮询 tail。
- **账号核对与费率校准**：控制台「🔥 积分消耗器」页新增两块。运营者从商汤后台
  看回真实用量 → 填进表格 → 预演 diff → 确认落盘并重启。改 `only` / `anchors` /
  `week_anchors` 走 `burner.yaml`，改 burned/credits/锚点走账本； burned 的修正
  **注入校准事件而不是覆盖 events**，否则重启后窗口口径在边界上跳变。

## 3.5 接入真实供应商（商汤日日新 / NVIDIA / Kimi）

仓库里已带两份**可直接复制**的真实配置模板：

```bash
cp config/providers.real.example.yaml config/providers.yaml
cp config/models.real.example.yaml    config/models.yaml
cp .env.example .env                  # 填入真实密钥
```

`.env` 是唯一放密钥的地方，启动时会被读入进程环境（见 §18 缺陷 6）。
`config/*.yaml` 与 `.env` 都已被 git 忽略。

### 3.5.1 商汤日日新 SenseNova —— 一把 Key 调 Kimi K3

| 项 | 值 |
|---|---|
| Base URL | `https://token.sensenova.cn/v1` |
| 协议 | OpenAI 兼容（也可用 Anthropic 兼容端点 `POST /v1/messages`） |
| 鉴权 | `Authorization: Bearer sk-xxx` |
| 申请 | <https://platform.sensenova.cn> → 控制台 → API Keys |
| 计费 | 公测期免费，但走**积分制**：滚动 5 小时 + 周额度，双池（通用池 / Flash-Lite 专属池） |

可用 model id（**都填在 `deployments[].model`，不是 `provider` 上**）：

| model id | 说明 |
|---|---|
| `kimi-k3` | 月之暗面旗舰，2.8T 参数、原生视觉、1M 上下文 ← **本方案的主角** |
| `deepseek-v4-flash` | 日常主力，1M 上下文，速度快 |
| `deepseek-v4-pro` | 旗舰推理，1M 上下文 |
| `glm-5.2` | 智谱旗舰，长程 Coding，1M 上下文 |
| `sensenova-6.8-flash-lite` | 商汤自家，看图 / OCR / 图表解读，256K |
| `sensenova-u1-fast` / `sensenova-u1.5-lite` | 生图专用，走 `/v1/images/generations`，**不是** chat 接口 |

> **`kimi-k3` 目前不在官方文档的模型清单里，但接口能正常识别并调用。**
> 属于平台提前开放的模型，随时可能调整——所以下面把 Kimi 官方平台配成第二部署做兜底。

```yaml
# config/providers.yaml
providers:
  - id: sensenova
    type: openai_compatible      # 关键：协议族是 OpenAI 兼容，不是「商汤」专属
    base_url: https://token.sensenova.cn/v1
    timeout: 300                 # K3 开思考模式会跑很久，别用默认 120
    credentials:
      - id: sensenova-01
        env: SENSENOVA_API_KEY_01   # 变量「名」，不要写成 ${SENSENOVA_API_KEY_01}
        priority: 100
```

### 3.5.2 NVIDIA NIM

| 项 | 值 |
|---|---|
| Base URL | `https://integrate.api.nvidia.com/v1` |
| 鉴权 | `Authorization: Bearer nvapi-xxx` |
| 申请 | <https://build.nvidia.com> → 任一模型页 → Get API Key |
| 注意 | 调用名**必须带厂商前缀**，如 `nvidia/llama-3.3-nemotron-super-49b-v1` |

```yaml
  - id: nvidia
    type: openai_compatible
    base_url: https://integrate.api.nvidia.com/v1
    credentials:
      - id: nvidia-01
        env: NVIDIA_API_KEY
```

### 3.5.3 Kimi 官方平台（可选，作为兜底）

商汤的 `kimi-k3` 是免费的，但没有 SLA 且 429 频繁。想要稳定就在
<https://platform.moonshot.cn> 开一个 Key，配成同一模型的**第二个部署**：
两个部署共用 `kimi-k3` 这个对外名字，商汤限流时调度器会自动切到官方。

```yaml
# config/models.yaml
models:
  - id: kimi-k3
    context_window: 1000000
    capabilities: { coding: 9.5, reasoning: 9.5, tool_use: 9.0, vision: 9.5, long_context: 10.0 }
    deployments:
      - id: kimi-k3-sensenova          # 部署 1：免费，优先
        provider_id: sensenova
        model: kimi-k3
        priority: 120
      - id: kimi-k3-moonshot           # 部署 2：付费，兜底
        provider_id: moonshot
        model: kimi-k3
        priority: 70                   # 数字小 = 排在后面
```

### 3.5.4 三层概念别混

| 层 | 写在哪 | 表示什么 | 例子 |
|---|---|---|---|
| Provider | `providers.yaml` | 一个上游端点 + 一组 Key | `sensenova` 指向 `token.sensenova.cn` |
| Deployment | `models.yaml` 的 `deployments[]` | 「哪个 provider 上的哪个上游模型」= **故障转移的最小单位** | `kimi-k3` 跑在 `sensenova` 上 |
| Model | `models.yaml` 的 `models[].id` | 你对外暴露、可被路由筛选的模型 | `kimi-k3` |
| Alias | `models.yaml` 的 `aliases[]` | 稳定入口，客户端只认它 | `zk-coding` |

`kimi-k3` / `high` 这类**模型级参数**（`context_window`、`capabilities`）写在模型上；
**部署级参数**（`priority`、`max_output_tokens`、`input_cost_per_mtok`、
`output_cost_per_mtok`、`request_requires`、`reasoning_effort`、`reasoning_efforts`、
`options`、`supported_params`）写在 deployment 上。写错层会直接报
`Extra inputs are not permitted`。

**推理等级（reasoning effort）**是模型自己支持的思考投入档位（低/中/高/超高/极致这类，
与积分无关）：`reasoning_efforts` 存供应商公布的可选档位（探测证据，不猜），
`reasoning_effort` 是网关默认下发值。优先级 **客户端 > 部署默认 > 不指定**——
Codex 的 `reasoning.effort` / 裸参数 `reasoning_effort` 都不会被网关默认盖掉。
客户端若同时给出多种思考控制写法（ZCode 3.17.2 实测会一次发四种：
`reasoning_effort`、`reasoning.effort`、`thinking`、`enable_thinking`），
`OpenAICompatibleAdapter.build_payload` 会在发往上游前统一收敛成扁平的
`reasoning_effort`：显式档位优先，`thinking.type=disabled` / `enable_thinking=false`
映射为 `none`，`thinking` / `enable_thinking` 两个字段本身不再透传——AMD 等
OpenAI 兼容上游对它们直接 400。档位值还会按部署声明的词表收敛
（`minimal→low`、`medium/xhigh→high`、`ultra→max`，来自官方预设的别名表）；
词表未知时原样透传，词表已知但值无法表达时省略该参数——宁可用上游默认档，
也不让严格上游 400。
目前只对 OpenAI 兼容链路注入。控制台部署卡片三态渲染：可调下拉 / 不支持（灰态）/
档位未知（「从供应商获取」）。

`max_output_tokens` 是**部署级**字段：

```yaml
    deployments:
      - id: kimi-k3-sensenova
        provider_id: sensenova
        model: kimi-k3
        max_output_tokens: 32768   # ✅ 在这里
```

### 3.5.5 启动与验证

```bash
# 填好 .env 后
uv run python scripts/init_db.py
uv run uvicorn app.main:app --host 127.0.0.1 --port 8317 --log-level info
```

启动日志会打印 provider / model / alias / credential 数量和**配置告警**，先看这里：

```
zkai.container: ZK-AI ready: 3 provider(s), 5 model(s), 7 alias(es)
```

然后：

```bash
curl.exe -s http://127.0.0.1:8317/health                     # 看 credentials.usable 是否 > 0
curl.exe -s "http://127.0.0.1:8317/admin/credentials" -H "X-Admin-Token: $ZKAI_ADMIN_TOKEN"
curl.exe -s "http://127.0.0.1:8317/admin/router/preview?model=zk-coding&prompt=write%20a%20function"
```

`/health` 的 `credentials.usable` 为 0 基本只有两个原因：变量名写错（看启动告警），
或者 Key 还没填进 `.env`。

改完 `config/*.yaml` 跑一次自洽性体检（悬空部署、不可解析 target、模型启用了但
0 个可用部署、「Key 不在 .env 里」的迁移缺口、外部改动未 reload）：

```bash
uv run python scripts/check_config.py
```

改完代码重启网关（托盘是父进程，不会自动拉起已退出的子进程）：

```bash
uv run python scripts/launch_hidden.py gateway
```

调用 Kimi K3（用别名，客户端不用知道后端是谁）：

```bash
curl.exe -s -X POST http://127.0.0.1:8317/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"zk-coding","messages":[{"role":"user","content":"写一个快速排序"}]}'
```

响应里的 `zk_ai` 字段会告诉你**实际**命中了哪个 provider / 模型 / Key：

- `resolved_model` = **真正处理这次请求的模型**（不是别名计划链的第一位；
  发生故障转移时它反映实际干活的那个，2026-09-21 修正）
- `provider` / `credential_id` = 实际命中的供应商与 Key
- `fallback_used` = 是否发生了故障转移


```json
"zk_ai": {
  "requested_model": "zk-coding",
  "alias": "zk-coding",
  "resolved_model": "kimi-k3",
  "provider": "sensenova",
  "credential_id": "sensenova-01",
  "attempt": 1,
  "fallback_used": false,
  "routing_reason": "... strategy=capability | order=[...] ...",
  "capability_scores": { "coding": 0.46, ... }
}
```

### 3.5.6 切换模型的三种方式

| 方式 | 怎么做 | 适用 |
|---|---|---|
| 选一个别名 | `"model": "zk-coding"` | 最常用，后端模型变了客户端不用改 |
| 直接点名模型 | `"model": "kimi-k3"` | 临时指定 |
| 改别名指向 | `PUT /admin/aliases/zk-coding` 热更新 | 不重启换后端 |
| 控制台热切换（`zk-auto` 专用） | `POST /admin/chatgpt {"model": "..."}` 或控制台「🤖 ChatGPT」按钮 | 桌面版 / CLI 客户端，下一条消息生效 |

**`zk-auto` 默认按能力分选模型**（`strategy=capability`）：别名里的 targets 顺序只是
兜底链，不决定首选。想让某个模型必定排第一，用控制台热切换——它会把该模型设为
`pin_first`（别名上的一个布尔标记），这一下会盖过能力分排序，目标模型必定领先，
其余目标仍按能力分排成兜底链。只影响 `zk-auto`，其他别名不受影响。


### 3.5.7 关于 429

商汤免费额度是「滚动 5 小时 + 周」双周期，跑推理模型几分钟就能烧完一个窗口，
撞 429 属正常。网关会先读上游返回的**正文**判断是哪种 429，再决定动作
（`cooldown.throttle_scopes` 可逐类改口径）：

| 429 正文里的信号 | 含义 | 默认动作 |
|---|---|---|
| `entitlement exhausted` / `quota` / `余额不足` | 套餐额度真用尽，几小时才重置 | 该供应商的 Key 一起冷却 30 分钟，**直接换模型** |
| `tpm` / `tokens per minute` | 每分钟 token 吞吐超了 | 同上，整体冷却 + 换模型 |
| `rpm` / `rps` / `Too Many Requests` | 发得太频 | 只冷这一把，换同部署的另一把 Key |

第三类才是「换同家下一把 Key → 全部冷却则转移到下一个部署」；前两类**不扫
兄弟 Key**——商汤的 `tpm` 桶是账号间共享的，扫 7 个账号只会拿回同一个 429
（本机实测 19,714 次 429 对 80,345 次成功，19.7% 的尝试纯空转）。
所以最有效的三件事是：

1. **多用几个账号**——额度按**账号**算，不是按 Key 算，见下方说明；
2. 把 `kimi-k3` 的第二部署指到 Kimi 官方（免费窗口用尽时自动花钱兜底）；
3. 非推理类请求走 `zk-fast` / `zk-cheap`（DeepSeek V4 Flash、6.8 Flash Lite），
   把贵的额度留给 `zk-reasoning`。

> **额度是按账号算的，不是按 Key 算的。**
> 同账号的多把 Key **共享同一份配额**，撞限流会一起撞；只有**跨账号**的 Key
> 才是互相独立的额度。所以「10 把同账号的 Key」并不比「1 把」多出多少余量。
>
> 网关按 429 类型决定冷却范围：`quota` / `throughput` 默认 `provider`
> （整个供应商一起冷 + 换部署），`frequency` / `unknown` 默认 `credential`
> （只冷这把）。**额度类 429 会把同 `account-*` 标签的 Key 一起冷却**
> （`tags` 在 `quota` + `account` 口径下才参与调度，见 `cooldown.throttle_scopes`）。
> ⚠ **`retry.max_credentials_per_deployment` 不是「能用几把 Key」，而是
> 「一个请求最多扫几把」**。本仓库现设 **3**，**故意小于账号数 9**——
> 设成等于账号数时，一个请求会把整池打进 60 秒冷却，紧接着的并发请求
> 0.01 秒内全部失败、一次上游都没发（2026-10-27 实测 154 条失败里 55 条是
> 这个形状）。加账号时**不要**跟着 +1；删掉这行会回落到代码默认 3，行为不变。
>
> 本项目商汤现役 **9 把 Key = 9 个账号，每账号正好一把**（01~09，2026-10-08
> 确认 01/02 不再同账号），所以有 9 份独立额度。`config/providers.yaml` 里
> 用 `tags: ["account-a"]`~`["account-i"]` 标出归属。
>
> 实测效果：`zk-k3` 在 try 到第 4 把（跨 4 个账号）时才拿到额度并成功返回。

> 注意：商汤与 Kimi 官方对 `kimi-k3` 的**计费方式不同**（积分 vs 按量付费）。
> 免费窗口里看起来「不要钱」，切到兜底部署就会真实扣费——`fallback_used: true`
> 就是发生转移的信号，`/admin/stats` 里能复盘每次转移。

### 3.5.8 `zk-auto` 按请求形状分派 + 历史裁剪

`zk-auto` 不是「永远打 targets[0]」。`app/routing/agent_auto.py` 在能力打分**之前**
按请求**形状**改写入口别名，形状是客观的，关键词不是：

| 形状信号 | 改写为 | 理由 |
|---|---|---|
| 历史里已有工具返回结果 | `zk-long` | Codex 84% 的工具轮只是 ack/diff/状态回执 |
| 估算 ≥ 100K tokens | `zk-long` | 1M 窗口才放得下 |
| 带工具 schema 且 ≥ 24K tokens | `zk-long` | 批量机械活 |
| 带图片 | `zk-vision` | 视觉是硬门槛，不是偏好 |
| 其余 | `zk-auto` | 短问题 / 代码 / 推理 / 规划轮，质量优先 |

改写只影响「哪条链参与排序」，不影响候选资格；`zk-long` 的目标列表里**根本没有
K3**，所以没有任何权重向量能把它捞回来。`TOOL_TURN_IS_MECHANICAL = False`
可关掉第一条（最常用）规则。改写目标别名不存在时**回落 `zk-auto` 并打
WARNING**，不会让整个 agent 工作负载 404。

**历史裁剪**（`ZKAI_TRIM_HISTORY_TOKENS`，默认 0 = 关闭）：zk-auto / Codex 客户端
每轮重发整段对话，turn 30 要为 turn 1..29 再付一遍。开启后
`app/services/history.py` 只删**旧**轮次，硬不变量有五条：system 前言、最后一轮、
未闭合的 `tool_call` 配对一律保留；后缀不许以 `tool` 开头（其 assistant call 已被
丢，上游直接 400）；裁剪后的估算不许超过预算（否则宁可不动）。
被删部分以一行 `[ZK-AI] 已省略更早的 N 条历史消息` 说明，并打 WARNING 日志。
**默认关闭**：删上下文可能改变答案，要不要这个换血是产品决策。
配了 `ZKAI_TRIM_SUMMARY_MODEL`（如 `fast`）后，被删段先经快模型压成结构化
摘要替代占位句：被删段按固定步长分块、块级缓存（裁剪点后移只重算尾块）、
未命中块并行摘要、拼装封顶保首块与最新块；tool output 进摘要前做确定性
瘦身（重复行/长串编码/diff 上下文行），主请求上下文不动。摘要失败/超时
退回占位句。每次裁剪的耗时、缓存命中、是否退回、裁掉量落 `requests` 行
（`trim_summary_ms` / `trim_summary_cache_hit` / `trim_summary_fallback` /
`trimmed_tokens`），首字慢可事后归因。
供应商可配 `first_byte_timeout`（秒，0=关）：流式开流后超时未吐首包就
换腿，不冷却不隔离；末腿超时把前面的腿重排一轮。给冷 prefill 长尾的
供应商（如 AMD）用，取值应明显高于其正常首包时间。

---

## 4. 架构分层

| 层 | 模块 | 职责 | 依赖方向 |
|---|---|---|---|
| 接口层 | `app/api/` | FastAPI 路由、鉴权、错误信封 | → services |
| 编排层 | `app/services/` | 请求生命周期、落库、健康检查、统计 | → routing / database |
| 路由层 | `app/routing/` | 别名解析、能力打分、候选排序、**执行**（Scheduler） | → providers / credentials |
| 凭据层 | `app/credentials/` | Key 池、状态机、轮换、冷却 | → models |
| 供应商层 | `app/providers/` | 各协议适配器（payload 构造 / 响应归一） | → core |
| 重试层 | `app/retry/` | 错误分类、退避计算、重试策略 | 无外部依赖 |
| 持久化 | `app/database/` | SQLAlchemy 2.x async 模型与仓储 | → core |
| 基础设施 | `app/core/` | 配置、错误类型、日志、脱敏、DI 容器 | 最底层 |

**关键设计**：Router 只做规划、**不做 I/O**；执行全部交给 Scheduler。因此路由逻辑
可以纯单元测试，不需要任何网络。

---

## 5. 目录结构

```
ZK-AI/
├── app/
│   ├── api/              # FastAPI 路由：chat / responses / models / health / admin
│   ├── core/             # config, container(DI), errors, logging, security
│   ├── credentials/      # cooldown, health(状态机), pool(Key 池), rotation
│   ├── database/         # db, models(ORM), repository
│   ├── models/           # Pydantic 领域模型: provider / credential / request / response
│   ├── providers/        # base, openai, anthropic, gemini, openrouter, ollama, factory
│   ├── retry/            # backoff, classifier(错误分类), policy
│   ├── routing/          # aliases, capability, router, scheduler, strategy
│   ├── services/         # health_service, model_service, request_service, usage_service,
│   │                     # chatgpt_service（ChatGPT/Codex 客户端配置，见 §3.6.3）
│   │                     # events/ 事件中台：规则匹配、语义去重、飞书推送、跳数熔断
│   │                     # agent/ 任务台（2026-11-14 按职责拆分）：
│   │                     #   service.py            门面（78 行，只做状态装配）
│   │                     #   service_session.py    会话生命周期 + SSE
│   │                     #   service_loop.py       任务循环 / 工具调度 / 审批
│   │                     #   service_delegate.py   外部执行体委派
│   │                     #   service_child.py      子任务派生
│   │                     #   service_common.py     共享常量 + _Running
│   │                     #   agent/cli/ 执行体适配层（registry/runner/adapters/launcher）
│   │                     #   agent/tools.py 工作区工具 · prompts.py 系统提示词
│   └── main.py           # create_app 工厂
├── config/               # *.example.yaml（可提交）+ *.yaml（本地，已忽略）
│                         # 另有 providers.real.example.yaml / models.real.example.yaml
│                         # —— 商汤日日新 + NVIDIA + Kimi 的可复制模板，见 §3.5
│                         # chatgpt.yaml / chatgpt.example.yaml —— 桌面版期望配置，见 §3.6.3
├── scripts/              # init_db, health_check, benchmark, mock_upstream, smoke_test,
│                         # setup_zcode, port_guard, zkai_client, backfill_cost,
│                         # start_gateway.cmd, burn_sensenova.py + start_burner.cmd（积分消耗器，见使用手册）
│                         # event_watch.py（事件信号采集）+ agent_worker.py（事件中台接单程序）
│                         # desktop_channels.py（桌面版通道只读盘点，A/B 两层）
│                         # desktop_acp.py（桌面版 ACP 客户端，支持加载已有会话，见 docs/总控大脑-能力矩阵与差距分析-20261105.md 附录 D/E）
│                         # 一键换机用外部 Skill 引擎，项目只留 .migrate/manifest.toml（见 §20.1）
├── tests/                # conftest + 70 个测试模块，1644 个用例，全部 Mock
├── 使用手册.md            # ⭐ 面向使用者：三步上手、改配置、常见问题（先看这个）
├── Dockerfile
├── docker-compose.yml
├── pyproject.toml        # 依赖 + ruff/mypy/pytest 配置
└── LICENSE               # MIT
```

规模：`app/` 123 个文件约 37,533 行，`tests/` 70 个测试模块 1644 个用例（约 29,778 行），
`scripts/` 23 个文件约 7,000 行。（口径：`find app tests scripts -name '*.py' | xargs wc -l`；
用例数由 `tests/test_doc_scale.py` 拿 pytest 真实收集数核对。）
数字更新至 2026-12-23（分块滚动摘要/可观测/tool 瘦身/首包超时）；此前 2026-11-23：harness「经常中断」的第三根因——①心跳 UA 白名单补
`deepseek-harness`（线上原文对不上 `ds-harness`，618 条请求零心跳）；
②新增 `request.stream_prefetch_timeout`（默认 10s，可热更）：预取超时**不取消**
在飞的 `anext`，先返回 200 + 心跳；③窗口外异常改流内 `error` 事件
（否则 Starlette 报 `already started` 并吞掉唯一错误信号）。三条流式路径结构一致，
补 9 条回归（每条路径各两条：心跳早于首块 / 窗口外失败变流内 error），
用例 1506 → 1515。详见 `docs/harness中断根因-20261123.md`。
数字更新至 2026-11-19：第一性原理审查后的四类修复——①客户端 `max_tokens` 截断
保护统一到适配器基类 `_clamped_max_tokens`（Anthropic/Gemini/Ollama 补齐，
此前只有 OpenAI 兼容路径有）；②热加载完整性重构：可热更字段原地生效
（含 retry:/request:/credential_rotation: 段），启动期字段点名「需重启」
（reload 返回值与 `/health` 的 `restart_required`，控制台「需要处理」面板有行）；
③修死键（`deploy.burner_dir`、顶层 `watch_config*` 补桥接，`request` 两守卫
补 YAML 入口），立「示例键必有消费方」「Settings 字段必须分类」两条守卫；
④SSE 注释行 UA 黑名单可配置（`request.sse_comment_denylist`，可热更）。
2026-11-29 反转：白名单→黑名单——默认对所有客户端发心跳，只有黑名单里的 UA 不发。
另把 conftest 的 .env 隔离清单改为从真实 .env 自动推导（手写清单漏项的同型坑）。
补 14 条回归，用例 1454 → 1468。详见 `docs/审查报告-20261119.md`。
数字更新至 2026-11-11：新增三个测试模块（CLI 模型清单「只有实测算数」、
额度 429 等重置点、独立脚本必须打 `/zkadmin`），统一前端设计 token 源，
把执行体模型实测结论落盘持久化，并补 13 条守卫（快照 5 条 + 上下文窗口 /
瞬时失败 4 条 + 限流 1 条 + 刷新路径 3 条），用例 1313 → 1343。
同日晚间续一：修控制台「加 Key」链路四个缺陷（凭据不盖 provider_id 导致删除
404 / reconcile 误清、YAML 同 id 凭据改成替换而非追加、verify 探测补兄弟 Key
回退、探测预算 1 → 200 token 防推理模型误杀），补 4 条回归（均经变异验证），
用例 1343 → 1347。
同日晚间续二：华为云 MaaS（provider HW）接入——按官方 Model List / 计费说明 /
Anthropic 兼容接口文档 / 下线公告补全 9 个目录 id 的预设（V4.1-Flash-1017 是
1M + none/low/high/max，不再是 256K 猜测；arkts-spark 的 id 带点；下线模型
带标），补 5 条回归，用例 1347 → 1352。
> ⚠ **2026-11-14 已整块删除**（下列记录只作历史）：MaaS 推理实测 **403**
> （`/v1/models` 返回 200 但账号无权限，是「目录 ≠ 权限」的第四例），且已欠费。
> 连带删掉它独占的模型 `deepseek-v4.1-flash-1017` 与服务器 `.env` 里的
> `HW_API_KEY_01`；`ds` 别名随之收敛成 `ds4.1m → deepseek-flash → ds4.1`。
> **别再把 HW 当第二供应商的现成方案。** 码道 CLI（AK/SK）是另一套东西，仍可用。
同日晚间续三：市场验证新增第五种结论 `not_served`（目录有·接口不服务）——
魔搭把开放权重的 Kimi-K3.1-Pro 列进目录却回 400「no provider supported」，
别再混进泛泛的「报错」；补 1 条回归（经变异验证），用例 1352 → 1353。
同日晚间续四：接入码道 CodeArts CLI 执行体（华为免费档，积分制）——
新增 CodeArtsAdapter（`codearts run -m provider/model --variant 强度`，
Windows 走原生 exe + 适配器补齐官方包装器的环境变量，AK/SK 经 .env 继承），
base 补「退出码 0 但认证失败」的识别（按 ASCII 变量名匹配，兼容终端转码）；
cli_tools 双配置加 codearts 工具与 cli-codearts 角色；补 5 条回归，
端到端实跑验证（未授权 → 正确分类 AUTH），用例 1353 → 1358。
2026-11-12 续：修码道执行体显示「CLI 自配模型」——根因是三处位置/状态问题：
AK/SK 放在 `~/.codeartsdoer/installers/.env`（CLI 与网关都不读）、folderTrust
受限模式让无头 `run`/`models` 一律报「文件夹未被信任」、`models`/`model`
配置留空。按官方 FAQ 放行目录信任、凭据同步进项目 `.env`、填入
`codearts models` 实测的 11 个 id；另修 `--manual_approval` 无头挂死（90s
实测）、effort 旋钮未暴露，并更正「CLI 输出 GBK」的误判（实为 UTF-8）。
补 2 条回归（均经变异验证），用例 1358 → 1360。
2026-11-12 午后续：修「@ 委派丢工作区」——`agent.html` 的多段委派 payload
只带 `items`，后端回落 `agent_workspace=.`（ZK-AI 项目根），再叠任务空间，
把刀具项目任务派进了错误目录。前端补 `payload.workspace = state.workspace`
（续接会话仍由后端优先用会话已存的 workspace），补前端静态守卫 + 后端
契约 2 条回归（均经变异验证），浏览器真机验抓到 body 里的 workspace，
用例 1360 → 1362。另用单变量 A/B 实证「降档」对码道 300s 超时无效：
同任务 max（43+ 轮工具）与默认档（31 轮）都超时，max + 极窄任务 49.8s 通过。
2026-11-12 下午续二：委派等待改成「进度可见、不白等」——CodeArtsAdapter
加 `--print-logs`（实测 +8.3s 起、1786 行实时日志，纯本地输出、零额外
请求/积分）；runner 边读边回调经 SSE 推 `cli_log`，前端折叠面板限行 120、
textContent 防注入；超时/取消回显已产生的输出；总时长 900s 兜底 + 空闲
180s（有心跳不砍）；「停止」真正 kill 子进程。真机验 + SSE 端到端收到
5 条进度事件；8 条回归均经变异验证，用例 1362 → 1370。
上一轮 2026-11-10 删 `/ui/report` 跳转壳与其路由，`_UI_PAGES` 自动少一页、
三个 parametrize 各少一例（1314 → 1311），新增守卫又补回 2 例 → 1313。
再上一次是 2026-11-08 晚（手机远控 M1，新增 `tests/test_ui_pages.py`），
此前为 53/1283/22,557/117/31,656——**文档规模必须跟着代码走**，
第三轮对抗式审查为此立了规矩：改动见 `docs/对抗式审查-20260929-第三轮.md`。

---

## 6. 配置

三层，**环境变量优先级最高**：

1. `.env`（本地秘密）
2. `config/config.yaml`（应用设置）、`config/providers.yaml`、`config/models.yaml`
3. 代码默认值

任意 YAML 值都支持 `${VAR}` / `${VAR:-default}` 插值。

### 6.1 `config.yaml` 常用项

```yaml
app:
  host: 0.0.0.0
  port: 8317
logging:
  level: INFO
  json: false                  # true = 每行一个 JSON 对象
database:
  url: ${ZKAI_DATABASE_URL:-sqlite+aiosqlite:///./data/zkai.db}
admin:
  enabled: true
  token: ${ZKAI_ADMIN_TOKEN:-}  # 空 = 不鉴权（仅限本地开发）
request:
  timeout: 120
  default_max_tokens: 1024
  trim_history_tokens: 0         # 历史裁剪预算（估算 tokens），0=关闭；见 §3.5.8
credential_rotation: priority   # priority | round_robin | weighted | least_failures | fastest
retry:
  max_retries_per_credential: 2
  max_credentials_per_deployment: 3
  max_deployments: 8            # ≥ 最长别名链的部署数，否则尾部部署进不了计划
  max_total_attempts: 8         # 单请求硬顶
  stream_open_retries: 1
  attempt_timeout_floor: 20.0   # 单次尝试的时间片下限（秒）；0=关闭，见 §3.5
  attempt_timeout_margin: 5.0   # 时间片里给下一条腿预留的余量（秒）
  base_delay: 0.5
  max_delay: 8.0
  multiplier: 2.0
  jitter: 0.3                   # ±30%
  jitter_mode: full             # full | equal | none
  respect_retry_after: true
health_check:
  mode: startup                 # manual | startup | scheduled | off
  interval_seconds: 900
  timeout: 20
cooldown:                       # 凭据冷却（秒）
  rate_limit_base: 60           # 分钟级 429：首次冷却，指数 ×2
  rate_limit_max: 900
  quota_cooldown: 1800          # 额度耗尽类 429：平铺长休，不指数放大
  quota_cooldown_max: 14400
  server_error_cooldown: 15
  deployment_cooldown: 30
  jitter: 0.15                  # ±15%，避免全池锁步复活
  throttle_scopes:              # 429 的冷却覆盖范围（按 ThrottleKind）
    quota: account              #   额度用尽：按账号冷（商汤额度按账号算）
    throughput: credential      #   tpm：按 Key 冷，让兄弟 Key 继续被试
    frequency: credential       #   rpm/rps：按 Key 计（NVIDIA 40rpm）
    unknown: credential         #   认不出来：维持旧的逐把行为
security:
  allow_inline_secrets: false   # true 允许 providers.yaml 内联密钥（仅开发）
```

### 6.2 环境变量

`ZKAI_HOST` `ZKAI_PORT` `ZKAI_LOG_LEVEL` `ZKAI_LOG_JSON` `ZKAI_DATABASE_URL`
`ZKAI_ADMIN_TOKEN` `ZKAI_CONFIG_DIR` `ZKAI_DATA_DIR` `ZKAI_REQUEST_TIMEOUT`
`ZKAI_HEALTH_CHECK_MODE` `ZKAI_HEALTH_CHECK_INTERVAL` `ZKAI_ALLOW_INLINE_SECRETS`
`ZKAI_CREDENTIAL_ROTATION` `ZKAI_ENVIRONMENT`
`ZKAI_RATE_LIMIT_BASE` `ZKAI_RATE_LIMIT_MAX` `ZKAI_QUOTA_COOLDOWN` `ZKAI_QUOTA_COOLDOWN_MAX`
`ZKAI_CODEX_HOME`（覆盖 `~/.codex` 位置，见 §3.6.3）

### 6.3 `providers.yaml`

```yaml
providers:
  - id: openai
    type: openai                      # openai | anthropic | gemini | openrouter | ollama | openai_compatible
    base_url: ${OPENAI_BASE_URL:-https://api.openai.com/v1}
    timeout: 120
    max_retries: 2
    credentials:
      - id: openai-01                 # 出现在日志/统计/admin API
        env: ${OPENAI_KEY_01_ENV:-OPENAI_KEY_01}
        priority: 100                 # 越大越优先
        weight: 1.0                   # weighted 轮换用
        max_consecutive_failures: 3   # 连续 5xx/超时多少次后转入冷却
```

> **秘密只写环境变量名，不写值。** `allow_inline_secrets: false` 时内联 `value:` 会被拒绝。
>
> **`env:` 里放的是「变量名」，不是「引用」。** `env: ${OPENAI_KEY_01_ENV:-OPENAI_KEY_01}`
> 的含义是「用 `OPENAI_KEY_01_ENV` 指向**另一个变量名**，未设置则用 `OPENAI_KEY_01`」，
> 用来在不改 YAML 的前提下把某个槽位改指到别的变量。
>
> 写成 `env: ${OPENAI_KEY_01}` 是**错的**：YAML 插值会把密钥本身展开进来，
> `env` 于是变成密钥值而非变量名。此时该 Key 状态仍是 `healthy`、不会有「变量未设置」
> 的报错，但每个请求都会 401；若密钥恰好只含标识符字符，还会被当成变量名写进日志和
> 数据库。启动时会打印 `... is not a valid environment variable name` 告警，
> 同时出现在 `/admin/health` 的 `config.warnings` 中。正确写法：
>
> ```yaml
>       - id: openai-01
>         env: ${OPENAI_KEY_01_ENV:-OPENAI_KEY_01}   # ✅ 变量名
>         # env: ${OPENAI_KEY_01}                    # ❌ 会展开成密钥本身
>         # env_var: OPENAI_KEY_01                   # ✅ 等价写法，最直白
> ```

### 6.4 `models.yaml`

```yaml
models:
  - id: gpt-5
    context_window: 400000
    capabilities: { coding: 9.5, reasoning: 9.5, vision: 8.5, speed: 6.0, cost: 4.0 }
    deployments:
      - id: gpt-5-openai             # 同一模型的主/备部署
        provider_id: openai
        model: gpt-5                 # 上游真实模型名
        priority: 120
        input_cost_per_mtok: 1.25
        options: { max_tokens_param: max_completion_tokens }
      - id: gpt-5-openrouter
        provider_id: openrouter
        model: openai/gpt-5
        priority: 80
```

---

## 7. 供应商与已验证的协议细节

所有适配器都对照官方文档核过，没有凭记忆臆造参数：

| Provider | 认证 | 端点 | 关键差异 |
|---|---|---|---|
| **OpenAI** | `Authorization: Bearer` | `POST /chat/completions` | 推理模型拒绝 `max_tokens`，部署级 `options.max_tokens_param` 可切到 `max_completion_tokens` |
| **Anthropic** | `x-api-key` + `anthropic-version: 2023-06-01` | `POST /messages` | `system` 是顶层字段（不在 messages 里）；工具是 `tool_use` / `tool_result` 内容块；流式走 `content_block_delta` |
| **Gemini** | `x-goog-api-key` 头（刻意不用 `?key=`，避免密钥进代理日志） | `POST /models/{model}:generateContent` / `:streamGenerateContent?alt=sse` | `contents[].parts[]`；工具是 `functionCall` / `functionResponse`；`generationConfig` |
| **OpenRouter** | `Authorization: Bearer` | 同 OpenAI | 额外带 `HTTP-Referer` / `X-Title` 归因头 |
| **Ollama** | 无需密钥 | `POST /api/chat` | **NDJSON** 流（每行一个 JSON），不是 SSE；本地默认关闭 |
| **`openai_compatible`** | 跟随上游 | 同 OpenAI | 任意 OpenAI 兼容端点的通用适配器 |

### 已用 `openai_compatible` 接过的真实端点

| 服务 | Base URL | 调用名/注意 | 计费 |
|---|---|---|---|
| 商汤日日新 SenseNova | `https://token.sensenova.cn/v1` | `kimi-k3` / `deepseek-v4-flash` / `glm-5.2` / `sensenova-6.8-flash-lite`；另有 Anthropic 兼容端点 `POST /v1/messages` | 公测免费，积分制双周期，429 常见 |
| NVIDIA NIM | `https://integrate.api.nvidia.com/v1` | 必须带厂商前缀，如 `nvidia/llama-3.3-nemotron-super-49b-v1` | build.nvidia.com 免费 credit |
| Moonshot / Kimi 官方 | `https://api.moonshot.cn/v1` | `kimi-k3`、`kimi-k2.7-code` | 按量付费 |
| WorkBuddy（本机 wb-proxy） | `http://127.0.0.1:8787/v1` | `hy3`（模型名 `wb-hy3`）；**只作点名调用，不要串进别名链**；JWT 由 `exports/_wbproxy` 自管，属脆弱凭据 | 订阅复用（hy3 当前免费） |

加自定义端点：把 `type` 设为 `openai_compatible`，或实现
`app.providers.base.ProviderAdapter` 后用 `register_adapter(type, cls)` 注册。

---

## 8. 模型别名

客户端只认别名。别名可以在 `config/models.yaml` 里声明，也可以运行时通过 admin API 改线。

> **⚠️ 模型名只在一个地方配：`config/models.yaml`。**
> `.env` / `.env.example` **只放密钥和服务地址**。往里写 `XXX_MODEL=...` 完全无效——
> 程序不会读它，也不会报错，你会以为改了其实没改。真正生效的两处是：
>
> | 想改什么 | 改哪里 |
> |---|---|
> | 某模型走哪个上游、叫什么名字 | `models[].deployments[].model` |
> | 别名指向哪些模型、优先级如何 | `aliases[].targets`（**顺序即优先级**） |
> | 用哪把 Key 调 | `providers[].credentials[].env`（填变量**名**，不是密钥本身） |
>
> 改完重启网关即可生效（当前配置：4 provider / 7 model / 10 deployment / 10 alias）。

内置兜底别名（`models.yaml` 未定义别名时自动生成）：

| 别名 | 策略 | 说明 |
|---|---|---|
| `zk-auto` | capability | 默认入口，按请求内容自动选 |
| `zk-coding` | capability | 代码生成 / 重构 |
| `zk-reasoning` | capability | 多步推理、分析 |
| `zk-fast` | speed | 低延迟优先 |
| `zk-cheap` | cost | 成本优先 |
| `zk-long` | capability | 超长上下文 |
| `zk-vision` | capability | 图像理解（`requires.vision: 1`） |
| `zk-local` | cost | 本地 / 自托管 |
| `zk-erpnext` | capability | 业务场景定制 |

本仓库 `config/models.yaml` 里实际声明的 10 个别名（覆盖上面的默认值）：

| 别名 | 策略 | 首位模型 | 说明 |
|---|---|---|---|
| `zk-auto` | capability | `kimi-k3` | 默认入口：K3 优先，挂了自动落到 GLM / DeepSeek / 6.8 Lite |
| `zk-k3` | priority | `kimi-k3` | **只用 K3，不兜底**——K3 异常时直接报错，便于看清真实状态 |
| `zk-lite` | priority | `sensenova-6.8-flash-lite` | 固定用商汤轻量模型，**完全不碰 K3** |
| `zk-coding` | capability | `kimi-k3` | 编程，门槛 `coding ≥ 7.0` |
| `zk-reasoning` | capability | `kimi-k3` | 深度推理，门槛 `reasoning ≥ 7.5` |
| `zk-vision` | capability | `kimi-k3` | 看图 / OCR，门槛 `vision ≥ 8.0` |
| `zk-long` | capability | `kimi-k3` | >256K 长上下文，门槛 `long_context ≥ 9.0` |
| `zk-fast` | speed | `sensenova-6.8-flash-lite` | 低延迟（不含 K3） |
| `zk-cheap` | cost | `sensenova-6.8-flash-lite` | 便宜优先，不消耗 K3 额度 |
| `zk-local` | priority | `nemotron-3-super` | 免费额度兜底：NVIDIA + 魔搭 |

`kimi-k3` 自身有 **3 个部署**（按 priority 降序尝试）：

| priority | provider | 上游模型名 | 备注 |
|---|---|---|---|
| 130 | `sensenova` | `kimi-k3` | 公测期免费；实测常报 `token plan entitlement exhausted` |
| 120 | `moonshot` | `kimi-k3` | 官方按量付费，最稳；key 未填时该部署自动跳过 |
| 40 | `nvidia` | `moonshotai/kimi-k3` | 免费预览；实测常报 `429 Too Many Requests` |

因此想稳定用 K3，**给 Moonshot 官方充值**是唯一可靠路径；否则 `zk-k3` 大概率返回 429，
而 `zk-auto` 会在耗尽重试后自动兜底到其它模型（请求仍然成功，只是不是 K3 跑的）。

别名支持**嵌套**（`zk-coding` → `[a, b]`，`a` 本身又是别名）与**环检测**。

运行时改线：

```bash
curl -s -X POST http://127.0.0.1:8317/admin/aliases \
  -H 'X-Admin-Token: <token>' -H 'content-type: application/json' \
  -d '{"name":"zk-coding","targets":["claude-sonnet","gpt-5"],"strategy":"capability"}'
```

实测：改线前 `zk-coding` 的候选是 `[mock-smart, mock-general]`，改线后立刻变成
`[mock-cheap]`，**客户端代码零改动**。

### 别名策略

| 策略 | 排序依据 |
|---|---|
| `capability` | 能力总分（默认） |
| `priority` | 别名的 targets 顺序优先，其次部署 priority |
| `cost` | cost 维度得分高者优先（10 = 最便宜） |
| `speed` | speed 维度得分高者优先 |
| `round_robin` | 带游标的轮询 |
| `weighted` | 按 priority 分带内加权随机 |

---

## 9. 能力路由

8 个维度（0–10 分）：`coding`、`reasoning`、`tool_use`、`vision`、`long_context`、
`structured_output`、`speed`、`cost`。

**第一条规则：硬门槛必须同时支配打分。** 任何进入 `minimums` 的维度，权重至少为
`8.0`（`capability.GATE_WEIGHT`）——否则门槛只起过滤作用，幸存者仍会被无关维度排序。

**需求推断**（从请求体读）：

| 信号 | 效果 |
|---|---|
| 消息里含图片 | `vision >= 1`（硬门槛） |
| 有 `tools` | `tool_use >= 1`（硬门槛） |
| 有 `response_format` | `structured_output >= 1`（硬门槛） |
| 命中代码关键词 / 代码块 | `coding` 权重 → 5.0 |
| 命中推理关键词（含中文「为什么/推理/证明/根因」） | `reasoning` 权重 → 5.0 |
| 估算输入 ≥ 24k tokens | `long_context` 权重 → 5.0 |
| 估算输入 ≥ 100k tokens | `long_context >= 1`（硬门槛） |

**优先级**：别名 `requires`（硬门槛）> 别名 `weights`（显式权重）> 请求推断。

**另有两类硬门槛**：上下文窗口不足（留 10% 余量给分词器差异）、部署被禁用。

`/admin/router/preview` 会完整回放这个决策过程：

```json
{
  "strategy": "capability",
  "alias": "zk-coding",
  "plan": [
    {"model": "mock-smart",   "score": 0.949647, "eligible": true},
    {"model": "mock-general", "score": 0.818098, "eligible": true}
  ],
  "minimums": {"tool_use": 1.0}
}
```

每个响应的 `zk_ai.capability_scores` 给出**逐维度贡献值**，可以解释「为什么是它」。

---

## 10. Key 池与状态机

```
         ┌──────────┐  429 / 连续 5xx 到阈值   ┌───────────┐
         │ HEALTHY  │ ───────────────────────▶ │ COOLDOWN  │
         └────┬─────┘                          └─────┬─────┘
              │ 401 / 403                            │ 冷却到期（惰性恢复）
              ▼                                      │
        ┌────────────┐                               │
        │ UNHEALTHY  │ ◀── 只能由健康检查/运维恢复    │
        └────────────┘                               │
              ▲                                      │
              │                                      ▼
        ┌────────────┐                         (回到 HEALTHY)
        │  DISABLED  │  ← 运维手动 / 环境变量缺失
        └────────────┘
```

| 失败类型 | 状态迁移 |
|---|---|
| 401 认证失败 | → `UNHEALTHY`（需健康检查或运维恢复） |
| 403 无权限 | → `UNHEALTHY` |
| 429 分钟级限流（tpm/rpm） | → `COOLDOWN`，尊重 `Retry-After`，连续限流指数增长（60→900s）。**范围**见 `cooldown.throttle_scopes`：`throughput` 默认 `provider`（整供应商一起冷，请求直接换部署），`frequency` 默认 `credential`（只冷这把） |
| 429 额度耗尽（`entitlement exhausted` 等） | → `COOLDOWN` **固定长休**（`quota_cooldown` 默认 30 分钟），不指数放大；默认 `provider` 范围，同 `account-*` 标签的 Key 一并冷却 |
| 5xx / 超时 / 连接错误 | 只计数；**连续**达到 `max_consecutive_failures` 才 → `COOLDOWN` |
| 400 / 404 / 413 / 409 / 422 | **不计数、不迁移**（调用方的错，见 §11） |
| 网关内部错误（INTERNAL：解析失败等） | **不计数、不迁移**——自家 bug 不惩罚健康的 Key |
| 成功 | → `HEALTHY`，计数清零，更新延迟 EMA |
| 冷却到期 | 下次选择时惰性 → `HEALTHY`（时长带 ±15% 抖动错峰复活；复活前已静默满 `rate_limit_max` 的，限流阶梯归零——「等待换不来恢复」的修复，见 §18 缺陷 10） |

> **529 刻意不冷却 Key**：它是模型/供应商级别的过载，应冷却 deployment 并故障转移，
> 而不是把一把好 Key 停掉。冷却时长见 `config.yaml` 的 `cooldown:` 段（§6.1）。
>
> **整池冷却时**，请求直接返回 503 `no_available_credential` 并携带 `Retry-After`
> 头（= 池中最早复活 Key 的剩余秒数），客户端可礼貌退避而非空转重试。

轮换策略：`priority`（默认，按优先级）、`round_robin`、`weighted`、
`least_failures`（连续失败数 → 成功率 → 优先级）、`fastest`（延迟 EMA）。

并发：整个池由 `threading.RLock` 保护，`pick()` 的选择 + 标记在用是原子的，
`in_flight` 计数让负载可见。

### 会话亲和（sticky session）

供应商的前缀缓存（prompt cache）**按账号计**：同一通对话若每轮被轮换到不同 Key，
等于反复放弃热缓存、让模型**重读并重算整段历史**（token 与延迟都会翻倍，思考模型
还会"重新思考"）。开启 `credential_affinity` 后，网关把每通对话钉到**上一步成功
的那把 Key** 上：

- 会话键优先取客户端传入的 `session_id`（次选 `user`），否则用「模型 + 首条消息」
  的哈希指纹——**与对话长度无关**，保证整通对话稳定映射到同一把 Key。
- 亲和是**偏好不是锁**：被钉的 Key 一旦冷却/故障，立即回退常规轮换；下一次成功
  自动把锚点挪到新 Key（即「换池子也有连续性」，等价于在 CC Switch 上换 key）。
- 滑动 TTL：每次成功续命 `ttl_seconds`，空闲超时才解除；`max_sessions` 做 LRU 上限
  （这两个键与 `enabled` 自 2026-10-24 起**热重载生效**，存盘即改，不用重启）。
- 命中效果可观测（2026-10-24 起）：成功日志带 `usage … cached=N (P%)`（网关估算的
  token 数会标 `(estimated)`，别当实报命中率）；锚点挪动有 `re-anchored: A -> B`、
  粘性 Key 被冷却/限流挤掉有 `pin skipped` 日志线——排查「Key 是否在跳」看这三样。
- 控制台「凭据池」用 📌N 显示每把 Key 当前钉住的会话数。

> 注意：token 数**不会**因换 Key 而"累积"——对话历史本来就要每轮随请求重发，这是
> OpenAI/Anthropic 协议的无状态设计。亲和省的是**前缀缓存重算**，不是历史本身。

---

## 11. 错误分类决策矩阵

`app/retry/classifier.py` 是重试/轮换/转移的**唯一真相来源**：

| 状态 / 原因 | retryable | switch_credential | switch_provider | 冷却范围 |
|---|:---:|:---:|:---:|---|
| 400 请求错误 | ✗ | ✗ | ✗ | — |
| 401 Key 无效 | ✗ | **✓** | ✗ | credential |
| 403 无权限 | ✗ | **✓** | ✗ | credential |
| 404 模型不存在 | ✗ | ✗ | **✓** | — |
| 408 请求超时 | ✓ | ✗ | ✗ | — |
| 409 冲突 | ✗ | ✗ | ✗ | — |
| 413 上下文过长 | ✗ | ✗ | ✗ | — |
| 422 无法处理 | ✗ | ✗ | ✗ | — |
| 429 限流 | ✗ | **✓** | ✗ | credential |
| 500 上游内部错误 | ✓ | **✓** | ✓ | — |
| 502 网关错误 | ✓ | **✓** | ✓ | — |
| 503 服务不可用 | ✓ | ✗ | **✓** | deployment |
| 504 网关超时 | ✓ | ✗ | **✓** | deployment |
| 529 过载（Anthropic） | ✓ | ✗ | **✓** | deployment |
| timeout（传输层） | ✓ | ✗ | **✓** | deployment |
| connection_error | ✓ | **✓** | ✓ | credential |
| unknown | ✗ | ✗ | ✓ | — |

`switch_credential` 的含义是：**先把该 Key 的重试预算用尽，再换同一部署下的兄弟 Key，
最后才故障转移到下一个部署**。

**返回给客户端的状态码规则**（`Scheduler._client_status_for`）：调用方错误与瞬时
错误**照映上游**；限流 → 429；凭据/可用性问题 → **503（绝不 401**，否则会误导客户端
以为自己的 Key 无效）。

---

## 12. 重试、退避与故障转移

三层嵌套循环：

```
for deployment in plan.candidates:              # 故障转移层（max_deployments）
    for credential in pool.candidates(provider):  # Key 轮换层（max_credentials_per_deployment）
        while retries <= max_retries_per_credential:  # 退避层
            attempt()
```

**有界性保证**：`max_total_attempts` 是全局硬顶（默认 8），循环入口处检查，结构上
不可能无限重试。

**退避**：`base_delay * multiplier^(n-1)`，上限 `max_delay`，叠加抖动
（`full` = ±jitter，`equal` = [delay*(1-j), delay]，`none` = 确定性）。
`respect_retry_after: true` 时尊重上游 `Retry-After`（上限放宽到 `max_delay * 4`）。

**流式重试只发生在第一个 chunk 到达之前**；已经开始输出后无法"撤回"，此时错误以
SSE `error` 事件形式下发。

**预检失败返回真实 HTTP 状态码**：若一个字节都没发出，网关返回 JSON 错误 + 正确状态码
（如 400/503），而不是 200 + 空流——否则客户端会把失败当成成功。

---

## 13. API 参考

### 13.1 OpenAI 兼容面

| 方法 | 路径 | 说明 |
|---|---|---|
| `POST` | `/v1/chat/completions` | 主入口，支持 `stream` |
| `POST` | `/v1/responses` | Responses API 子集（内部转译为 chat；含工具调用与流式完整事件链，Codex CLI 可用） |
| `GET` | `/v1/models` | 模型 + 别名清单 |
| `GET` | `/v1/models/{id}` | 单个模型/别名详情 |
| `GET` | `/health` | 存活与池状态 |
| `GET` | `/docs` | Swagger UI |

### 13.2 Anthropic 兼容面

| 方法 | 路径 | 说明 |
|---|---|---|
| `POST` | `/v1/messages` | Anthropic Messages 协议（Claude Code 直连），支持 `stream` |
| `POST` | `/v1/messages/count_tokens` | 启发式输入 token 估算 |

**响应头**（每次请求都带）：

```
X-ZKAI-Request-Id: chatcmpl-...
X-ZKAI-Provider: mock
X-ZKAI-Credential: mock-01
X-ZKAI-Model: mock-smart
X-ZKAI-Attempt: 1
X-ZKAI-Fallback: true          # 仅在发生故障转移时出现
```

**响应体**额外带 `zk_ai` 路由元数据：

```json
{
  "id": "mock-1789032138347",
  "object": "chat.completion",
  "model": "zk-coding",
  "choices": [{"index": 0, "message": {"role": "assistant", "content": "..."}, "finish_reason": "stop"}],
  "usage": {"prompt_tokens": 5, "completion_tokens": 20, "total_tokens": 25},
  "zk_ai": {
    "request_id": "chatcmpl-d8bb6aca298b4ea18d25aa04",
    "requested_model": "zk-coding",
    "alias": "zk-coding",
    "resolved_model": "mock-smart",
    "provider": "mock",
    "credential_id": "mock-01",
    "attempt": 1,
    "routing_reason": "requested=zk-coding | alias=zk-coding | strategy=capability | order=['mock-smart-dep','mock-general-dep'] | hints: code-like content detected -> coding weight raised",
    "capability_scores": {"coding": 0.2914, "reasoning": 0.1202, "tool_use": 0.4417, "priority": 0.0475},
    "latency_ms": 11.29,
    "finish_reason": "stop",
    "fallback_used": false,
    "cooldowns": {}
  }
}
```

### 13.2 运维面 `/admin/*` 与 Web 控制台

**浏览器打开 `http://127.0.0.1:8317/ui`** 即可使用内置 Web 控制台（同源零外部依赖、
无需构建）。左侧是导航，右侧是内容区，共五个视图：

| 视图 | 能干什么 |
|---|---|
| 📊 总览 | 供应商可用性、**两个总数字**（可用凭据 / 60 分钟失败率——其余成功率、token、成本在「凭据池」「用量统计」，不再复制）；**顶部「需要处理」面板把配置层面待手动的問題一次列清，每行带一键修复**；一键健康检查 / 重载配置 / 清空冷却 |
| 🩺 体检 | 打开即加载的「慢在哪 / 派给谁 / 为什么」视图，实时区 10 秒自刷（原 `/ui/report` 独立页已于 2026-11-10 删除，路由一并下线） |
| 🔑 凭据 | 每把 Key 的状态徽章、优先级、配额用量、冷却倒计时；逐把启用 / 禁用 / 解除冷却；加删 Key、供应商管理、主动配额限额 |
| 🧩 模型 | 模型 → 部署 → 供应商全景；**路由预览**（不花钱就能看到某个请求会怎么走）；**模型市场**（探测供应商真实可用模型，点选即预填上下文/能力/价格）；**执行体与价格**（外部 CLI 能调哪些模型、什么价，二级入口） |
| 📈 用量 | 按天 / 供应商 / 模型 / 凭据的 token 与等价成本 |
| 📨 请求记录 | 多条件筛选 + 分页；点击任意一行看**每一次尝试**的上游错误原文与路由决策 |
| 📡 事件流 / 🤖 Agent 任务台 / 📁 任务空间 | 自动化板块的三个内嵌页（iframe），分别对应 `/ui/events`、`/ui/agent`、`/ui/taskspaces` |
| 🔥 积分消耗器 | 已停用（`config/burner.yaml` 的 `disabled: true`），侧栏灰显；进去是只读账本与日志 |

侧栏按**对象**分四组（巡检 / 配置 / 观测 / 自动化），不按操作分——详见
`docs/界面交互方案.md` §1–§2。2026-11-10 改版前是「按操作开面板」，
同一个模型对象散落在三个一级入口里。

页面壳公开、不含数据，所有数据仍走下面鉴权的 `/admin/*`。界面文案、接口报错文案
全部为中文；`/admin/*` 返回的 `error.type` 机器码与 HTTP 状态码保持不变。
汉化由 `tests/test_console_zh.py` 守门（DOM 钩子契约 + 无残留英文 UI 文案）。

`/admin/*` 除 `/docs` 外全部需要 `X-Admin-Token` 或 `Authorization: Bearer`（仅在配置了
`admin.token` 时；`admin.enabled: false` 会整体返回 404）。

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/ui` | Web 管理控制台（页面壳公开，数据接口仍鉴权） |
| `GET` | `/admin/providers` | 供应商及其凭据概览 |
| `POST` | `/admin/providers` | 新建/编辑供应商（回写 `providers.yaml`，编辑不动 Key） |
| `DELETE` | `/admin/providers/{id}` | 删除供应商（有模型引用时 409） |
| `GET` | `/admin/providers/{id}/models` | 探测该供应商真实可用模型（模型市场数据源） |
| `POST` | `/admin/providers/{id}/credentials` | 给供应商加 Key（回写 `providers.yaml`，Key 本体只存 `.env`） |
| `DELETE` | `/admin/providers/{id}/credentials/{cred}` | 删 Key（回写 `providers.yaml`） |
| `PUT` | `/admin/providers/{id}/limits` | 改限额（回写 `providers.yaml`，重启不丢） |
| `DELETE` | `/admin/providers/{id}/limits` | 恢复 YAML 限额 |
| `GET` | `/admin/models` | 模型、部署、能力分 |
| `POST` | `/admin/models` | 新建/编辑模型（回写 `models.yaml`） |
| `DELETE` | `/admin/models/{id}` | 删除模型（回写 `models.yaml`；被别名引用时 409） |
| `GET` | `/admin/credentials` | Key 池快照（脱敏）+ 统计 |
| `POST` | `/admin/credentials/{id}/enable` | 启用 Key |
| `POST` | `/admin/credentials/{id}/disable` | 禁用 Key |
| `POST` | `/admin/credentials/cooldowns/clear` | 清空冷却（立即重试） |
| `GET` | `/admin/aliases` | 别名表 + 解析结果 |
| `POST` | `/admin/aliases` | 创建/替换别名（热更新） |
| `DELETE` | `/admin/aliases/{name}` | 删除别名 |
| `GET` | `/admin/router/preview` | **解释**路由决策，不执行 |
| `GET` | `/admin/health` | 详细健康报告 + 探测历史 |
| `POST` | `/admin/health/check` | 立即探测（只调 `GET /models`，不消耗推理配额） |
| `GET` | `/admin/stats` | 用量、成本、错误率、客户端对比、可选子系统使用量、最近请求 |
| `GET` | `/admin/requests` | 请求日志：状态/供应商/别名/模型/错误 筛选 + 分页 |
| `GET` | `/admin/requests/{id}` | 单请求详情 + 全部 attempt（含上游错误原文） |
| `POST` | `/admin/config/reload` | 重读 YAML，热替换别名与适配器 |
| `GET` | `/admin/chatgpt` | ChatGPT/Codex 桌面版全量状态（期望配置 / 磁盘现状 / 漂移 / auth.json / 网关端口） |
| `PUT` | `/admin/chatgpt/client` | 保存期望客户端配置到 `config/chatgpt.yaml`（`apply=true` 同时 patch `~/.codex/config.toml`） |
| `POST` | `/admin/chatgpt/apply` | 按期望配置重写本机 `~/.codex/config.toml`（写前备份） |
| `POST` | `/admin/chatgpt/sync-env` | 把网关令牌写进用户级环境变量（修桌面版「Missing environment variable」/ 令牌陈旧） |
| `POST` | `/admin/chatgpt` | 热切换：把模型提到 `zk-auto` 链首（不重启桌面版） |
| `GET` | `/admin/burner` | 消耗器现状快照（每账号窗口账 / 限流 / 停靠 / 费率） |
| `PUT` | `/admin/burner/config` | 改 burner.yaml 的运营参数（并发 / 上下限 / only / 锚点），保存后重启 |
| `GET` | `/admin/burner/reconcile` | 账号核对的当前快照（账本 + 配置，表单初值） |
| `POST` | `/admin/burner/reconcile` | 核对预演（只读）：逐账号 diff，差值 >2000 且 >5% 标红 |
| `PUT` | `/admin/burner/reconcile` | 核对落盘：burned/credits 写账本，only/anchors/week_anchors 写 burner.yaml |
| `POST` | `/admin/burner/calibrate` | 按后台实扣积分反推费率（采纳后走 reconcile 通道落盘并重启） |
| `GET` | `/admin/burner/log/stream` | SSE 实时日志（预热 40 行 + 字节偏移 tail，只输出完整行） |
| `GET` | `/admin/burner/log/tail` | 日志尾部一次性文本（SSE 断了前端降级用的兜底） |

**控制台的写操作都是「文件即真相」**：模型/别名/供应商/Key/限额的改动直接回写
`config/*.yaml`（ruamel 保注释往返），删掉的条目重启/reload 不会复活；
数据库只当查询镜像。模板模式（只有 `.example.yaml`）才回退到数据库暂存，
页面会提示"模板模式：只存数据库，未改文件"。

`/admin/router/preview` 支持模拟各种请求形态，用来回答「为什么走了这个模型」：

```bash
curl -s "http://127.0.0.1:8317/admin/router/preview?model=zk-coding&prompt=write%20a%20python%20function&tools=2&json_mode=true" \
  -H 'X-Admin-Token: <token>'
```

---

### 13.3 ZK-Agent 任务台（`/ui/agent`）

网关进程内的 Codex 式批量任务跑批器（无新进程/端口）：浏览器里给一句话任务，
agent 循环「LLM → 工具调用 → 回填结果 → 再 LLM」直到给出总结。**不是 IDE 替代品**
——定位是批量改写、挂机跑批这类无人值守任务，以及展示网关的路由/统计能力。

实现要点：

- **进程内直调**：每步非流式调 `RequestService.chat`（带 tools），复用别名路由、
  凭据池、限额与用量统计；`session_id = agent-{sid}` 触发凭据亲和，长任务钉在同一把 Key
- **工具两层**：`read_file / list_dir / search_files / grep` 只读直执行；
  `write_file / run_command` 是否停下审批由会话的**权限档**决定——
  `default`（界内写文件直接做、命令仍批准）/ `ask`（两者都批准）/ `full`（都不再批准）。
  要审批时 `prepare` 渲染 diff/命令预览并校验黑名单，用户批准后才 `perform`。
  **黑名单与越界检查在 `perform` 里还会再跑一次**，所以免审批路径同样拦得住。
  所有路径 `resolve()` 后必须落在工作区（新建任务时选文件夹，默认
  `ZKAI_AGENT_WORKSPACE`）内，`..`/绝对路径/符号链接逃逸一律拒绝
- **熔断**：单任务步数默认**不设上限**（`ZKAI_AGENT_MAX_STEPS=0`，填正数恢复上限）、
  并发会话数（`ZKAI_AGENT_MAX_CONCURRENT=3`，超出的排队）、上下文超限（
  `ZKAI_AGENT_CONTEXT_TOKEN_LIMIT`）触发临时摘要压缩
- **持久化**：`agent_sessions` / `agent_messages` 两张表；transcript 行本身就是
  LLM 重放历史（user/assistant/tool 三种 role + kind 区分显示行），重启后可回看，
  中断会话接着发消息即续跑；启动时把无主 running 会话标记 `interrupted`
- **事件流**：`GET .../events` SSE（snapshot 回放 + 实时事件 + 15s 心跳），前端用
  fetch 流消费（EventSource 无法带 admin token 头）

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/ui/agent` | 任务台页面（页面壳公开，数据接口鉴权） |
| `GET` | `/admin/agent/models` | 会话可选的模型/别名清单 |
| `GET` | `/admin/agent/fs/list?path=` | 工作区选择器：列子目录 + 盘符 + 常用位置 |
| `GET` | `/admin/agent/sessions` | 会话列表（惰性清理僵尸 running） |
| `POST` | `/admin/agent/sessions` | 创建会话并启动循环 `{task, model?, workspace?, permission?}` |
| `GET` | `/admin/agent/sessions/{id}` | 会话详情 + 全部 transcript 行 |
| `POST` | `/admin/agent/sessions/{id}/messages` | 终态会话追加任务（重放历史续跑） |
| `POST` | `/admin/agent/sessions/{id}/permission` | 改权限档 `{permission}`（运行中立即生效） |
| `POST` | `/admin/agent/sessions/{id}/cancel` | 取消（挂起的审批一并拒绝） |
| `DELETE` | `/admin/agent/sessions/{id}` | 删除会话（执行中 409） |
| `POST` | `/admin/agent/sessions/{id}/approvals/{aid}` | 审批决定 `{approved, remember}` |
| `GET` | `/admin/agent/sessions/{id}/events` | SSE 事件流 |

`ZKAI_AGENT_ENABLED=false` 整体下线（`/admin/agent/*` 与页面同时消失）。

---

## 14. 流式输出

请求里带 `"stream": true` 即返回 `text/event-stream`：

```
data: {"id":"mock-...","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"role":"assistant","content":"mock "}}]}

data: {"id":"mock-...","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"reply "}}]}

...

data: {"id":"mock-...","object":"chat.completion.chunk","choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{...}}

: zkai-meta {"request_id":"chatcmpl-...","alias":"zk-auto","resolved_model":"mock-smart","provider":"mock","credential_id":"mock-01","attempt":1,"routing_reason":"...","capability_scores":{...},"latency_ms":11.29}

data: [DONE]
```

设计要点：

- 纯 `data:` + `data: [DONE]`，OpenAI SDK 原样可解析。
- 路由元数据走 **SSE 注释行**（`:` 开头），任何 SSE 解析器都会忽略，**不可能污染 chunk 流**。
- `usage` 只在 `stream_options.include_usage: true` 时出现，与 OpenAI 一致。
- 客户端断开 → 通过 `request.is_disconnected()` 轮询感知，取消上游请求、关闭上游连接，
  请求记录为 `cancelled`。
- 正常消费完 `end` 事件后关闭生成器**不算**断连（这是一个真实踩过的坑，见 §18）。

---

## 15. 健康检查

| 模式 | 行为 |
|---|---|
| `manual` | 只在 `POST /admin/health/check` 时探测 |
| `startup` | 启动时探测一次 |
| `scheduled` | 按 `interval_seconds` 周期探测 |
| `off` | 完全关闭 |

探测只调供应商的 `GET /models`，**不消耗推理配额**。探测结果会驱动 Key 状态：
健康 → 恢复 `UNHEALTHY`/`COOLDOWN` 的 Key；失败 → 标记 `UNHEALTHY`。

`/health` 返回 `healthy` / `degraded` / `starting`：所有供应商都不可用时为 `degraded`。

`scripts/health_check.py` 提供无需启动服务的命令行探测（适合 cron / 监控探针）。

---

## 16. 数据库

默认 SQLite（`data/zkai.db`），任何 SQLAlchemy async URL 都可替换
（如 `postgresql+asyncpg://user:pass@host:5432/zkai`）。

| 表 | 内容 |
|---|---|
| `providers` | 供应商镜像（不含密钥） |
| `models` | 模型与能力分 |
| `deployments` | (provider, upstream model) 及优先级/成本 |
| `credentials` | Key 元数据 + 计数器 + `secret_ref`（环境变量名，**不是密钥**） |
| `model_aliases` | 别名定义 |
| `requests` | 每次请求：状态、路由原因、延迟、token、成本 |
| `request_attempts` | 每次尝试：provider/model/credential/状态/错误类型/延迟 |
| `usage_records` | token 与成本明细（按天聚合用） |
| `health_checks` | 探测历史 |

```bash
python scripts/init_db.py                        # 建表 + 同步配置镜像
python scripts/init_db.py --show                 # 打印已落库的行
python scripts/benchmark.py --runs 50 --model zk-auto   # 压测 + 延迟分位
python scripts/benchmark.py --stream --json             # 压流式路径，输出 JSON
```

---

## 17. 日志与安全

**日志**：`app/core/logging.py`。支持文本与 JSON 两种格式，通过 `contextvars` 自动给
每条日志带上 `request_id / attempt / provider / credential / model`：

```json
{"ts":"2026-09-10T09:22:18.834Z","level":"WARNING","logger":"zkai.routing.scheduler",
 "msg":"attempt 1 failed: rate_limit_error (429) on mock/mock-model-fail-429",
 "request_id":"chatcmpl-...","attempt":1,"provider":"mock","credential":"mock-01"}
```

**安全边界**（`app/core/security.py`）：

- 密钥**只**从环境变量解析，`${VAR}` / `${VAR:-default}`。
- 日志中的 `authorization` / `x-api-key` / `api_key` / `token` / `secret` 等字段自动
  替换为 `***`；`redact_text()` 还会清洗散落在自由文本里的 `sk-...` 形态字符串。
- 数据库只存 `secret_ref`（环境变量名）与不可逆指纹，**从不存密钥本体**。
- admin API 返回的凭据只有掩码（`sk-...abcd`）与指纹。
- admin 鉴权用 `hmac.compare_digest` 常量时间比较，防时序侧信道。
- `admin.enabled: false` 时整个 `/admin` 面返回 404，攻击面归零。

---

## 18. 测试

**1644 个用例，全部通过，零网络、零真实配额。**

```bash
uv run pytest -q                                   # 全量
uv run pytest tests/test_retry.py -v               # 单模块
uv run pytest --cov=app --cov-report=term-missing  # 覆盖率
```

| 文件 | 覆盖内容 |
|---|---|
| `tests/conftest.py` | `FakeAdapter`（可编排行为、记录每次调用）、`Harness`（真实容器 + 内存 SQLite + 零耗时 sleeper） |
| `tests/test_errors.py` | 26 种错误分类的**契约表**（状态 → retryable/switch_*/冷却） |
| `tests/test_retry.py` | 退避与抖动边界、策略上限、重试预算、Key 轮换、冷却、故障转移深度、取消传播 |
| `tests/test_key_pool.py` | 状态机全部迁移、5 种轮换、冷却到期惰性恢复、并发安全 |
| `tests/test_router.py` | 别名解析/嵌套/环检测、能力打分、硬门槛、4 种策略排序、preview |
| `tests/test_api.py` | 全部 HTTP 端点、SSE 形状、流式预检状态码、admin 鉴权、断开连接 |
| `tests/test_config.py` | `.env` 注入进程环境、`${VAR}` 插值与默认值、env 优先于 YAML、三文件端到端加载、`*.example.yaml` 兜底、凭证配置告警 |
| `tests/test_adapters.py` | **只在真实端点上才会暴露的形状**：推理模型只回思考内容、`base_url` 尾斜杠、带厂商前缀的模型名 |
| `tests/test_deploy_config.py` | 部署形态：公网入口显式配置 / 回落 host:port / remote 判定、`config.yaml` 的 `deploy` 段桥接、`/health` 的 deploy 块 |
| `tests/test_burner_log.py` | 消耗器日志：增量游标、半行不拆条、文件缺失不断流、截断后重置、降级 tail |
| `tests/test_burner_reconcile.py` | 账号核对：anchors 序列化往返、逐账号 diff、校准事件注入（窗口口径连续）、停靠、费率反推、重启三形态 |
所有测试都用 `FakeAdapter`，**不会**发出任何真实请求。

### 开发过程中被测试/冒烟测出来的 11 个真实缺陷

1. **Scheduler 控制流错误**：`break` 只跳出退避循环，未能正确推进到下一个 Key/部署，
   导致 429/超时的轮换与故障转移不可靠，取消记录也会丢。→ 引入 `_Next` 枚举，
   用 `_decide()` / `_decide_open_stream()` 显式表达「下一步去哪」。
2. **流式预检失败被吞成 200**：`RequestService.stream` 把异常降级成 SSE `error` 事件，
   HTTP 层永远看到 200。→ 未发出任何数据前**重新抛出**，让上层返回真实状态码。
3. **400 污染 Key 统计**：客户端错误虽然不轮换 Key，却仍计入 `failure_count`，
   会拉低 `success_rate`、影响 `least_failures` 轮换、并虚高 `/admin/stats` 错误率。
   → 客户端错误只记录观测，不动计数器。
4. **正常结束的流被误记为 `cancelled`**：消费方收到 `end` 后 `break` 并 `aclose()`，
   生成器仍悬挂在 `yield end` 上，`GeneratorExit` 被误判为断连。
   → 用 `terminated` 标志区分「正常终止后关闭」与「中途断连」。
5. **无可用 Key 时的伪尝试编号重复**：某部署的 Key 全在冷却中时，`execute()` 把编号
   内联成 `attempt_number + 1` 却不落库、`stream()` 分支干脆不记录，
   审计表里于是出现重复的 `attempt: 1`。→ 两个分支都先自增再记录，
   与真实尝试共用同一套编号与落库路径。
6. **`.env` 被静默忽略**：`pydantic-settings` 只把 `.env` 读进 `Settings` 对象，
   而凭证是由 `resolve_env_reference()` 直接读 `os.environ` 的——
   所以密钥写在 `.env` 里永远不会生效，且没有任何提示。
   → 新增 `load_dotenv_file()`（`override=False`，真实环境变量优先），
   在 `load_app_config()` 开头调用。
7. **`env:` 被插值展开成密钥本身**（见 6.3）：Key 仍显示 `healthy`、不报「变量未设置」，
   但每个请求 401；含标识符字符的密钥还会被当作变量名写进日志与数据库。
   → `AppConfig.validate()` 增加两条校验（`env` 不是合法变量名 / `env`、`value` 全空
   却被启用），启动日志与 `/admin/health` 的 `config.warnings` 都会给出提示。
8. **推理模型的回答被思考内容挤空**：商汤 `*-flash-lite`、DeepSeek `*-pro`、
   Kimi K3、GLM-5.2 都是推理模型，先输出思考再输出答案。当 `max_tokens` 偏小时，
   上游返回 `content: ""` + `finish_reason: "length"`，思考内容在 `reasoning` 字段里。
   网关原样透传，调用方拿到 **HTTP 200 + 空字符串**，且没有任何提示。
   → `normalize_response()` 在 `content` 为空时回填 `reasoning`
   （兼容 `reasoning` / `reasoning_content` 两种命名），并加
   `content_recovered_from_reasoning: true` 标记，同时确保 `finish_reason` 为 `length`。
   **这条只有接真实供应商才会暴露**，mock 上游永远返回正常形状。
9. **流式路径把整段回答丢在 `delta.reasoning_content` 里**：魔搭 ModelScope
   （`Qwen/Qwen3.8-Flash-Next`、`deepseek-ai/DeepSeek-V4-Flash-0731` 实测）
   在**流式**下把答案全部塞进 `delta.reasoning_content`，而 `delta.content`
   自始至终是空字符串。`ChunkDelta` 的 `extra="allow"` 让这个字段能通过校验，
   于是网关忠实地转发了一串**空 delta**——客户端渲染出空白消息，
   但上游其实 200 成功、用量也照常计。缺陷 8 只修了非流式路径，
   流式是**同一个坑的另一半**。
   → `ChatCompletionChunkChoice.recover_reasoning_only_delta()` 在 `content` 为空时
   把 `reasoning_content` 提升为 `content`（同样兼容两种命名、同样打标）；
   `OpenAICompatibleAdapter._recover_reasoning_only_chunks()` 在流式循环里逐块调用。
   实测修复后同一请求从「0 字节输出」变为 27 个 chunk / 252 字符。
   **教训**：推理型供应商的「思考字段」在流式与非流式下是两套代码路径，
   修一处必须同时验证另一处。
10. **限流计数只增不减，用户等待换不来恢复**：`consecutive_rate_limits` 只在成功或
   手动启用时归零，冷却到期自动恢复（`refresh()`）时保留。线上实测（ZCode 连续
   调 `zk-k3` 写代码）：每轮请求把 5 个账号的 Key 逐个撞 429，计数器一路爬到
   冷却 900s 封顶；随后即使额度窗口部分恢复，下一次 429 仍从高位继续 +1——
   **zk-k3 连续 503 了 15 分钟，用户的等待反而背上了更高的历史包袱**。
   → `refresh()` 恢复时检查：距上次 429 已安静超过 `rate_limit_max`（900s）
   才清零计数。短冷却（60s→立刻再撞→120s）的指数退避语义保持不变；
   只有「躺满整个最长冷却周期」才视为重新开始计。加 2 个回归测试
   （短歇保梯子 / 满歇清零）。
11. **`strip_reasoning` 盖不住回填进 `content` 的思考**：开关本意是「隐藏思考气泡」，
   但上游 content 为空时缺陷 8/9 的回填会先把思考提升进 `content` 并打标
   `content_recovered_from_reasoning`——字段级剥离只删 reasoning 键，正文里的
   思考文本原样漏出，用户照样看到英文思考（2026-09-13 冒烟实测）。
   → `_strip_reasoning_fields()` 见到打标即把正文置空并除标；截断信号仍由
   `finish_reason=length` 承担。**教训**：显式开关的语义要穿透「回填」这类
   跨层变换；开关与防空白守卫冲突时，要在交互点显式裁决。
12. **新增供应商后适配器没注册**：`POST /admin/providers` 更新了 config / 凭据池 /
   限速器，唯独没碰 Router 的 adapter 表——而 `_adapters` 只在启动和 reload 时重建。
   于是加完供应商再点「探测模型」就 500：`provider 'X' is unknown or disabled`
   （把"我没注册"说成"不存在或禁用"，极具误导性）。删除同理，adapter 会残留。
   → `Router` 增加 `upsert_adapter()` / `remove_adapter()`，两个端点各调一次；
   顺带修掉 `loop.create_task` 无强引用的 RUF006（GC 会在关连接前回收任务）。
13. **真实 Key 被粘进凭据 ID 栏**：控制台「加 Key」只让填环境变量名、没有填 Key 的位置，
   运营者于是把 Key 粘到「ID」——于是一把 64 位密钥以 credential id 的形态流进
   `providers.yaml`、DB、控制台和日志，而它引用的环境变量在 `.env` 里并不存在。
   → 表单补「Key 值」字段 + 后端 `write_env`：密钥写 `.env`（gitignore）、
   YAML 只记变量名，并即时写 `os.environ` 让新 Key 无需重启即生效；
   `looks_like_secret()` 对「40+ 位无分隔串当 id」硬拦。
14. **Anthropic 协议的 `thinking` 块被整块丢弃**：StepFun 每次回复都带
   `{type: thinking}` 块，适配器只读 `text` / `tool_use`。`max_tokens` 偏小、
   截断发生在思考阶段时，调用方拿到 **HTTP 200 + 空正文 + 无任何解释**——
   正是缺陷 8 在 Anthropic 协议侧的同一个坑。→ thinking 文本按项目既有约定进
   `reasoning` extra，走 `_recover_reasoning_only_content()` 回填（该 helper 父子类
   重复定义，已上移到 `ProviderAdapter`；顺带补上 tool_calls 轮不回填的漏洞）。
15. **模型能力靠命名猜**：预设表按 `flash` / `vision` / `long` 等关键词猜能力，
   `step-5-preview` 一个都不沾 → 判成 1M 上下文但 vision=0、long_context=5，
   能力路由直接选错。而 StepFun 的 `GET /models` 明明给了
   `max_input_tokens` / `enable_vision_input` / `enable_reason` /
   `reasoning_effort_support_list`。→ `app/models/discovery.py` 归一各厂元数据字段
   （**未提及的字段恒为 None，绝不编造**，前端据此区分「实测 / 预估」），
   `model_catalogue()` 透出原始条目，实测压过手写预设。

另外修掉了 `"stop" if saw_content else "stop"` 这类死分支、`Repository` 里跨类型复用
`row` 变量等 40+ 个静态检查问题，以及托盘「打开控制台」硬编码 8317 端口
（换端口后点不开）、`upsert_list_entry` 的 `_sync_entry` 删键导致整条模型被清空
（改模型条目必须把 `deployments` 原样带回）。

**静态检查**：

```bash
uv run ruff check app tests scripts   # All checks passed!
uv run mypy app scripts               # Success: no issues found in 138 source files
```

> `mypy` 只检查交付代码（`app/`、`scripts/`）。`tests/` 在 `pyproject.toml` 中显式排除：
> 测试大量使用鸭子类型替身（`StubRequest`、可空的 `pool.get()`），
> 为它们补 `cast` 无助于证明 `app/` 的正确性。

---

## 19. Docker

```bash
docker compose up --build          # 网关 :8317
docker build -t zk-ai .
docker run --rm -p 8317:8317 \
  -e OPENAI_KEY_01=sk-... \
  -e ZKAI_ADMIN_TOKEN=change-me \
  -v "$PWD/data:/app/data" \
  -v "$PWD/config:/app/config:ro" \
  zk-ai
```

镜像基于 `ghcr.io/astral-sh/uv`，多阶段构建；以非 root 用户运行；`HEALTHCHECK`
直接打 `/health`。`docker-compose.yml` 里已配好数据卷、日志轮转和环境变量占位。

---

## 20.1 一键换机（迁移全部 Key / 配置 / 数据）

换机用**一键换机 Skill**（`~/.claude/skills/my-skills/one-click-migrate/`），
项目自带的 `migrate.py` / `export_machine.cmd` / `import_machine.cmd` 已删除。
项目侧只保留 `.migrate/manifest.toml`（声明搬什么，可提交、不含密钥值）。

整套可迁移状态 = `.env`（所有 Key）+ `config/*.yaml`（供应商/模型/别名/消耗器/
桌面版期望配置）+ `data/zkai.db`（用量、Agent 会话、限额账本）+ 消耗器账本
`data/burn_state.json` / `data/rate_limits.json`。

- **旧电脑**：触发一键换机 Skill（说「一键换机」），或手动跑引擎 CLI
  `migrate.cmd export --root .` → 口令交互输入 → 得到加密 `.enc` 包。
- **搬文件**：包拷到新电脑（任意方式）。
- **新电脑**：装 uv → 跑一次 `scripts/start_gateway.cmd`（建 `.venv`）→
  触发 Skill 导入（或 `migrate.cmd import <包> --root .`）→ 默认只写不存在的文件，
  覆盖加 `--on-conflict overwrite`（旧文件先进 `backup-<时间戳>/`）。

**Skill 引擎不做、需要手工做的两件事**（`.migrate/manifest.toml` 里有标注）：

1. **桌面版客户端配置**：Skill 不 patch `~/.codex/config.toml`。导入后打开
   控制台「🤖 ChatGPT」面板，点「保存并写入」把 `config/chatgpt.yaml` 的期望配置
   写进新电脑的 config.toml（旧文件备份为 `.bak-时间戳`，app 段落保留）。
2. **用户级环境变量**：Skill 不写 `ZKAI_API_TOKEN`。导入后在新电脑跑
   `setx ZKAI_API_TOKEN "<与 .env 同值>"`（或控制台面板点「🔧 同步令牌到用户环境变量」），
   然后**重启桌面版**（含托盘退出）才读到。报 `Missing environment variable` 就是这步没做。

安全说明：

- 迁移包是 **PBKDF2 + HMAC 加密**的自包含 `.enc`（仅依赖 Python 标准库），
  口令错了立刻报错，不会解密出垃圾。**口令丢了无法找回**。
- 包与 `backup-*/` 都含全部明文 Key，已在 `.gitignore` 忽略；别发公开群。
- 导出是**在线备份**（SQLite backup API），网关正在写也不会拿到半提交的页。
- 只想搬配置不要历史：用 `--profile machine-only`（manifest 里已定义，排除数据库）。
- **在已经跑过网关的机器上重导（含本机自我修复）：先从托盘右键「退出」再导入**。
  导入会先备份并删除目标机上残留的 `data/zkai.db-wal` / `-shm`——留着上一代的
  WAL 去开新库，就是 `database disk image is malformed`。
- 启动失败不再静默：托盘进程自己的输出在 `data/tray_gateway.log`（消耗器为
  `data/tray_burner.log`），网关进程输出在 `data/gateway.log`。托盘没起来时
  `start_gateway.cmd` 会留在窗口里打印退出码和日志末尾，不会再「闪退后一无所知」。

换机的坑与常见问题见使用手册「一键换机」一节。

---

## 20. 开发约定

```bash
# 一次性：dev 依赖是 optional extra，plain uv sync 不会装
uv sync --extra dev

# 迭代期：只跑改动相关的测试（实测全量 136s -> 相关 17s）
.venv\Scripts\python.exe scripts\quick_test.py

# 提交前必须全绿（quick_test 不能替代这一组）
uv run ruff check app tests scripts
uv run mypy app scripts
uv run pytest
```

> `scripts/quick_test.py` 按 `git status` 的改动路径映射到测试文件；横切文件
> （`app/main.py` / `core/container.py` / `core/errors.py` / `tests/conftest.py`）
> 与未登记的路径**一律回落全量**——宁可慢，不许静默漏跑。映射表本身有测试
> （`tests/test_quick_test_map.py`）。

- **行宽 110**、`target-version = py312`。
- 全量 `async/await`；I/O 全部 `httpx.AsyncClient`（连接池复用、每 provider 一个）。
- 领域模型一律 Pydantic v2（`ConfigDict(extra="forbid")` 防拼写错误）。
- 分层的依赖方向单向向下；`Router` 不做 I/O，`Scheduler` 不做路由决策。
- 新增供应商：实现 `ProviderAdapter`，在 `app/providers/factory.py` 注册，
  再加一组 `FakeAdapter` 驱动的测试。
- 新增错误码：先改 `classifier.py` 的决策矩阵，再补 `tests/test_errors.py` 契约表。
- 新增 `ZKAI_*` 配置项：**没有 YAML 桥接**（`_SETTINGS_SECTIONS` 不含它们），
  改 `config/config.yaml` 是静默无效——必须同时补 `.env.example` 一行中文注释
  和使用手册排查表，否则用户只能靠猜。
- 改路由前先查 alias 有没有 `pin_first`：`strategy.py` 的 pin 分支**只按
  `target_index` 排，不看 score、不看 `request_requires` 门槛**，一个静态 pin 会让
  低分模型赢下所有请求、门槛完全失效（2026-09-27 实测 24 条真实轮次 100% 打偏）。
  热切换的 pin 由 `app/api/admin.py` 硬编码，YAML 里不该再静态配它。

---

## 21. 已知限制与后续计划

- **`/v1/responses` 是有状态/托管工具之外的完整子集**：`instructions`、`input`
  （message / `function_call` / `function_call_output`）、扁平 `tools`、
  `tool_choice`、`reasoning.effort`、流式完整事件链均已支持（Codex CLI 0.154+
  只走这条 wire，已实测工具调用闭环）。`store` / `include` /
  `prompt_cache_key` / `previous_response_id` 接受但忽略——网关无状态，
  客户端每次重放全量对话。托管工具（web_search 等）与 reasoning summary
  明细尚未实现。
- **凭据的加密存储**：当前依赖环境变量/密钥管理系统；若要在库里存密文，
  需要接入 KMS（会引入新的威胁模型）。
- **多租户与配额**：目前是个人网关，没有租户维度；若要多用户共享，
  需要在 `requests` 上加 tenant 维度并做门控。
- **成本为「公开牌价等价成本」**：`input_cost_per_mtok` / `output_cost_per_mtok`（USD/百万 token）
  是配置的公开牌价，**免费渠道也按牌价折算**，用于回答"这趟相当于花了多少"；
  付费渠道这里即真实成本。按**实际命中的部署**计价（`meta.deployment_id` 贯穿 usage/requests）。
  不区分缓存命中/阶梯定价；牌价改动只影响**之后**的记录，历史可用
  `python scripts/backfill_cost.py --apply` 幂等回填。控制台同时显示 ≈¥（`CNY_RATE`）。
- **推理模型的空回复**：`max_tokens` 过小时，推理模型会把预算全花在思考上。
  网关已回填 `reasoning` 并打标（见 §18 缺陷 8），但**治本办法是给够 `max_tokens`**
  （建议 ≥ 800，或让网关按模型自动加预算）。

---

## License

MIT — 见 [LICENSE](LICENSE)。
