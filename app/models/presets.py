"""Curated model presets: official specs + pre-filled capability/price for common models.

The marketplace lists a provider's *raw* upstream model ids, but a raw id alone is
not enough to configure a gateway model: it needs a context window, max output,
an 8-dimension capability score and a price. This table carries those defaults so
"add a model" is a one-click pick.

**规格数字只写官方文档核实过的**（``spec_source="official"``），出处写在注释里。
没核对到的一律 ``spec_source="estimated"``，表单会标「预估」而不是冒充实测。
``GET /models`` 探测到的数字（上下文等）仍然压过预设——见 ``provider_models``。

Presets are keyed by *family* (bare model name without vendor prefix).
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class ModelPreset:
    """Pre-filled defaults for one model family, optionally provider-specific.

    **必须按供应商拆**：同一模型在不同供应商的档位/参数/上限可能不一样
    （例：kimi-k3 商汤有 low/medium/high/max，月之暗面官方只有 low/high/max）。
    ``provider=None`` 表示通用预设；带 provider 的条目优先命中。
    """

    family: str
    display_name: str
    context_window: int
    capabilities: dict[str, float] = field(default_factory=dict)
    input_price: float = 0.0  # USD per 1M tokens
    output_price: float = 0.0
    description: str = ""
    #: Vendors that carry this family; used to hint which provider to deploy on.
    providers: tuple[str, ...] = ()
    #: 本条预设限定的供应商 id；``None`` = 通用（任何供应商都能用）。
    provider: str | None = None
    #: 官方默认 max_tokens / 可设上限。``None`` = 官方没写，别猜。
    max_output_tokens: int | None = None
    max_output_tokens_max: int | None = None
    #: ``official`` = 上下文/输出/档位来自官方文档；``estimated`` = 没核对到，经验预估。
    spec_source: str = "estimated"
    #: 推理力度档位（reasoning effort）——**官方文档**给的可选值。
    #: 空 = 还没核对到官方文档，别猜。
    reasoning_efforts: tuple[str, ...] = ()
    #: 官方默认档（如 deepseek-flash 默认 high）。
    reasoning_effort_default: str = ""
    #: 兼容别名 → 原生档（如 deepseek-flash: minimal→low, medium/xhigh→high,
    #: ultra→max）。客户端用 Codex 词表时在这里收口。
    reasoning_effort_aliases: dict[str, str] = field(default_factory=dict)
    #: 官方文档写的工具调用 / 结构化输出支持情况。``None`` = 没核对到，别猜。
    supports_tools: bool | None = None
    supports_structured_output: bool | None = None
    #: 官方文档的参数推荐与使用限制（原文口径，表单只读展示）。
    spec_notes: tuple[str, ...] = ()
    #: 说明与规格最后一次对照官方文档核对的日期（ISO，如 ``2026-12-22``）。
    #: 预设是静态快照，市场会显示「核对于 YYYY-MM-DD」，让运营者看见它有多新；
    #: 留空 = 还没做过有据可查的核对（表单不冒充已核对）。
    docs_checked_at: str = ""

    def official_facts(self) -> list[dict[str, str]]:
        """官方规格只读行（表单展示用）。

        **有核实值的字段就显示**，不再整段 all-or-nothing——部分核实也要摊开，
        只在 ``spec_source != "official"`` 时在行尾标「预估」。没核实的字段直接不出现。
        """
        estimated = self.spec_source != "official"
        tag = "（预估）" if estimated else ""
        rows: list[dict[str, str]] = []
        if self.context_window:
            rows.append({
                "label": "上下文窗口",
                "value": f"{self.context_window:,} tokens{tag}",
                "meaning": "官方文档写的一次请求最大输入长度",
            })
        if self.max_output_tokens is not None:
            limit = f"{self.max_output_tokens:,}"
            if self.max_output_tokens_max is not None:
                limit += f"（最大 {self.max_output_tokens_max:,}）"
            rows.append({
                "label": "最大输出",
                "value": f"{limit}{tag}",
                "meaning": "官方默认 max_tokens；括号内为可设上限",
            })
        if self.reasoning_efforts:
            rows.append({
                "label": "推理力度",
                "value": " / ".join(self.reasoning_efforts)
                + (f"（默认 {self.reasoning_effort_default}）" if self.reasoning_effort_default else ""),
                "meaning": "官方文档给的可选档位，越高越慢也越准",
            })
        if self.supports_tools is not None:
            rows.append({
                "label": "工具调用",
                "value": "支持" if self.supports_tools else "不支持",
                "meaning": "function calling / 工具调用",
            })
        if self.supports_structured_output is not None:
            rows.append({
                "label": "结构化输出",
                "value": "支持" if self.supports_structured_output else "不支持",
                "meaning": "JSON / Schema 结构化输出",
            })
        if self.input_price or self.output_price:
            rows.append({
                "label": "牌价 $/Mtok",
                "value": f"入 {self.input_price} / 出 {self.output_price}",
                "meaning": "官方或公开渠道单价，仅用于成本估算",
            })
        for note in self.spec_notes:
            rows.append({"label": "使用须知", "value": note, "meaning": "官方文档原文口径"})
        return rows


#: Hand-tuned presets for the families we know and use.
#: 规格出处标注在每条注释里；**没核实的不写具体数字**。
def _deepseek_v41_preset(
    family: str,
    display_name: str,
    description: str,
    *,
    providers: tuple[str, ...],
    notes: tuple[str, ...] = (),
    price: tuple[float, float] = (0.28, 1.13),
) -> ModelPreset:
    """DeepSeek V4.1 Flash 通用预设（1214 版官方口径，2026-12-22 核对）。

    不绑定供应商：魔搭 / AMD / 华为云等用同一套模型级规格；各家的渠道差异
    （价格、id 前缀）由各自的供应商专属条目或说明补充。
    """
    return ModelPreset(
        family=family,
        display_name=display_name,
        context_window=1_048_576,
        capabilities={
            "coding": 9.0, "reasoning": 9.0, "tool_use": 9.0, "vision": 9.0,
            "long_context": 10.0, "structured_output": 9.0, "speed": 9.0, "cost": 10.0,
        },
        input_price=price[0],
        output_price=price[1],
        description=description,
        providers=providers,
        max_output_tokens=131_072,
        max_output_tokens_max=393_216,
        spec_source="official",
        reasoning_efforts=("none", "low", "high", "max"),
        reasoning_effort_default="high",
        reasoning_effort_aliases={
            "minimal": "low", "medium": "high", "xhigh": "high", "ultra": "max",
        },
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "上下文 1M；max_tokens 默认 131072，范围 [1, 393216]；思考 token 与正文共享配额",
            "reasoning_effort 原生 none/low/high/max（默认 high）；"
            "minimal→low、medium/xhigh→high、ultra→max",
            "支持文本、图片与视频输入（视频目前仅 Chat Completions 接口）；"
            "带 tools 需回传历史 reasoning_content",
            *notes,
        ),
        docs_checked_at="2026-12-22",
    )


def _amd_preset(
    family: str,
    display_name: str,
    context_window: int,
    description: str,
    *,
    capabilities: dict[str, float],
    tools: bool = True,
    reasoning: bool = True,
    reasoning_efforts: tuple[str, ...] = (),
    reasoning_effort_default: str = "",
    reasoning_effort_aliases: dict[str, str] | None = None,
    spec_notes: tuple[str, ...] = (),
) -> ModelPreset:
    """AMD Token Factory 条目（事实来自 2026-12-22 拉取的 /v1/models）。

    AMD 目录自带 context_length / input_modalities / supported_parameters，
    但 description 是运维样板话（"Dynamic sglang-router service managed by
    Model Ops"），不能直接展示给运营者——所以说明文案按模型本身写在这里。
    """
    return ModelPreset(
        family=family,
        display_name=display_name,
        context_window=context_window,
        capabilities=capabilities,
        description=description,
        providers=("AMD",),
        provider="AMD",
        spec_source="official",
        reasoning_efforts=reasoning_efforts,
        reasoning_effort_default=reasoning_effort_default,
        reasoning_effort_aliases=dict(reasoning_effort_aliases or {}),
        supports_tools=tools,
        supports_structured_output=tools,
        spec_notes=(
            "AMD Token Factory：OpenAI 兼容接口，每日免费额度（pts，北京时间 00:00 重置）",
            *spec_notes,
        ),
        docs_checked_at="2026-12-22",
    )


_PRESETS: tuple[ModelPreset, ...] = (
    # --- 商汤 SenseNova（platform.sensenova.cn/docs，2026-10-23 核对）---------- #
    ModelPreset(
        family="sensenova-6.8-flash",
        display_name="商汤 6.8 Flash",
        # platform.sensenova.cn/docs：messages「支持1 M 上下文窗口」；
        # max_tokens 默认 64K、范围 [1,128K]。
        # ⚠ 上游 /v1/models 目录自作主张报 context_length=262144 —— **是错的**，
        # 2026-11-04 实测：一次请求塞进 1,047,678 prompt tokens 正常返回，
        # 再多才 400。别信目录那个数（见 context_conflict 判别）。
        context_window=1_048_576,
        capabilities={
            "coding": 8.0, "reasoning": 8.0, "tool_use": 8.0, "vision": 9.0,
            "long_context": 10.0, "structured_output": 8.0, "speed": 8.0, "cost": 10.0,
        },
        input_price=0.0, output_price=0.0,
        description="商汤 6.8 Flash（6.9 的前代）：多模态智能体，长程任务执行 + 长期记忆",
        providers=("sensenova",),
        provider="sensenova",
        max_output_tokens=65_536,
        max_output_tokens_max=131_072,
        spec_source="official",
        # 官方文档：minimal/low/medium/high/xhigh/max，默认 high。
        # **刻意不收 none**：6.8-flash 文档写「不支持关闭思考」，实测传 none 或
        # thinking.type=disabled 时接口不报错，但思考泄进 content——回答开头是
        # "Here's a thinking process: ..."/"We need to compute ..."，正文被埋在
        # 后头且常带 标记残留。对客户端来说这是脏回答，不是"省了思考"。
        reasoning_efforts=("minimal", "low", "medium", "high", "xhigh", "max"),
        reasoning_effort_default="high",
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "上下文 1M、max_tokens 默认 64K 上限 128K（官方文档；目录里的 262144 是旧值）",
            "思考默认开启且不可真正关闭：传 none / thinking.type=disabled 不报错，"
            "但思考会泄进 content，开头是 Here's a thinking process: 一类独白",
            "思考 token 与正文共享 max_tokens——预算给小了会只有思考没有正文"
            "（finish_reason=length、content 为空）",
        ),
        docs_checked_at="2026-12-22",
    ),
    ModelPreset(
        family="sensenova-6.9-flash",
        display_name="商汤 6.9 Flash",
        # platform.sensenova.cn/docs（2026-12-18 构建，2026-12-22 核对）：
        # 「支持 1M 上下文窗口」；max_tokens 默认 65536，范围 [1, 393216]。
        # 上游 /v1/models：context_length=1048576, max_output_length=393216。
        context_window=1_048_576,
        capabilities={
            "coding": 8.5, "reasoning": 8.5, "tool_use": 8.5, "vision": 9.5,
            "long_context": 10.0, "structured_output": 8.5, "speed": 8.5, "cost": 9.0,
        },
        # 2026-12-14 发布口径：API 定价每百万 tokens 输入 ¥1 / 输出 ¥4 / 缓存命中 ¥0.1
        input_price=0.14, output_price=0.56,
        description="商汤新一代多模态智能体：3D / 动态影像创作与复杂任务执行，Token 效率更高",
        providers=("sensenova",),
        provider="sensenova",
        max_output_tokens=65_536,
        max_output_tokens_max=393_216,
        spec_source="official",
        # 官方文档：reasoning_effort 支持 none（关思考）/ low / high / max，默认 high；
        # minimal 映射 low，medium / xhigh 映射 high。
        reasoning_efforts=("none", "low", "high", "max"),
        reasoning_effort_default="high",
        reasoning_effort_aliases={
            "minimal": "low", "medium": "high", "xhigh": "high",
        },
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "上下文 1M、max_tokens 默认 65536 上限 393216（官方文档；上游目录同为 1M / 393216）",
            "思考默认开启，可 reasoning_effort=none 或 thinking.type=disabled 关闭；"
            "档位 low / high / max",
            "思考 token 与正文共享 max_tokens；普通任务建议 1024~4096，思考模式建议 ≥ 4096",
            "结构化输出仅 json_object（官方文档未列 json_schema）；"
            "API 定价 输入 ¥1 / 输出 ¥4 / 缓存命中 ¥0.1 每百万 tokens",
        ),
        docs_checked_at="2026-12-22",
    ),
    ModelPreset(
        family="sensenova-6.8-flash-lite",
        display_name="商汤 6.8 Flash Lite",
        # List Models: context_length=262144, max_output_length=65536
        context_window=262_144,
        capabilities={
            "coding": 7.0, "reasoning": 7.0, "tool_use": 8.0, "vision": 9.0,
            "long_context": 7.0, "structured_output": 7.5, "speed": 9.5, "cost": 10.0,
        },
        input_price=0.20, output_price=0.60,
        description="轻量高效的多模态智能体：数据分析与复杂信息呈现，速度快",
        providers=("sensenova",),
        max_output_tokens=65_535,
        max_output_tokens_max=65_536,
        spec_source="official",
        reasoning_efforts=("none", "low", "medium", "high", "max"),
        reasoning_effort_default="high",
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "max_tokens 范围 [1, 65536]，默认 65535",
            "思考模式默认开启；reasoning_effort=none 或 thinking=disabled 可关",
        ),
        docs_checked_at="2026-12-22",
    ),
    ModelPreset(
        family="sensenova-u1.6-lite",
        display_name="商汤 U1.6 Lite",
        # 图片创作模型（官方文档：独立图像生成接口 /v1/images/generations，
        # **不是** Chat Completions）。没有对话上下文窗口，市场会标「非对话模型」。
        context_window=0,
        capabilities={
            "coding": 0.0, "reasoning": 0.0, "tool_use": 0.0, "vision": 0.0,
            "long_context": 0.0, "structured_output": 0.0, "speed": 0.0, "cost": 0.0,
        },
        description="商汤图片创作模型（图像生成接口，非对话模型，不能加入对话链路）",
        providers=("sensenova",),
        provider="sensenova",
        spec_source="official",
        supports_tools=False,
        supports_structured_output=False,
        spec_notes=(
            "图片生成 / 编辑模型，走 /v1/images/generations 或 /v1/images/edits，不是 Chat Completions",
            "支持 2K / 4K 分辨率（最大 4096×4096，宽高为 32 的倍数）",
        ),
        docs_checked_at="2026-12-22",
    ),
    ModelPreset(
        family="sensenova-6.7-flash-lite",
        display_name="商汤 6.7 Flash Lite",
        context_window=256_000,
        capabilities={
            "coding": 6.5, "reasoning": 6.5, "tool_use": 7.5, "vision": 9.0,
            "long_context": 7.0, "structured_output": 7.0, "speed": 9.0, "cost": 10.0,
        },
        input_price=0.15, output_price=0.50,
        description="商汤上一代 Flash Lite",
        providers=("sensenova",),
        provider="sensenova",
        spec_source="estimated",
    ),
    ModelPreset(
        family="deepseek-flash",
        display_name="DeepSeek V4.1 Flash",
        # 「上下文长度最高支持 1M Tokens」；max_tokens 默认 131072，范围 [1, 393216]
        context_window=1_048_576,
        capabilities={
            "coding": 9.0, "reasoning": 9.0, "tool_use": 9.0, "vision": 9.0,
            "long_context": 10.0, "structured_output": 9.0, "speed": 9.0, "cost": 10.0,
        },
        input_price=0.27, output_price=1.10,
        description="DeepSeek V4.1 Flash（1214 版）：日常主力，公告 id 为 deepseek-flash",
        providers=("sensenova",),
        max_output_tokens=131_072,
        max_output_tokens_max=393_216,
        spec_source="official",
        # 原生 none/low/high/max，默认 high；兼容映射 minimal→low, medium/xhigh→high, ultra→max
        reasoning_efforts=("none", "low", "high", "max"),
        reasoning_effort_default="high",
        reasoning_effort_aliases={
            "minimal": "low", "medium": "high", "xhigh": "high", "ultra": "max",
        },
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "当前版本：DeepSeek V4.1 Flash 1214（官方模型总览 2026-12-18 更新）",
            "max_tokens 范围 [1, 393216]，默认 131072；思维链超限会截断思考",
            "支持文本、图片与视频输入（视频目前仅 Chat Completions 接口）",
            "Chat 接口 reasoning_effort=\"none\" 可关思考；Messages 接口 output_config.effort=none 关不掉",
            "thinking 不支持 adaptive；带 tools 时需回传历史 reasoning_content",
        ),
        docs_checked_at="2026-12-22",
    ),
    ModelPreset(
        family="deepseek-v4-flash",
        display_name="DeepSeek V4 Flash",
        # 「上下文长度最高支持 1M」；max_tokens 默认 64K（思考）/ 8K（非思考），max 档 128K
        context_window=1_048_576,
        capabilities={
            "coding": 8.5, "reasoning": 8.5, "tool_use": 9.0, "vision": 0.0,
            "long_context": 10.0, "structured_output": 9.0, "speed": 9.0, "cost": 10.0,
        },
        input_price=0.27, output_price=1.10,
        description="V4 Flash（上一代 0731）。别与 V4.1 Flash 混——后者 id 是 deepseek-flash",
        providers=("sensenova", "modelscope", "nvidia"),
        max_output_tokens=65_536,
        max_output_tokens_max=131_072,
        spec_source="official",
        reasoning_efforts=("none", "low", "medium", "high", "max"),
        reasoning_effort_default="high",
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "max_tokens 默认 64K（思考）/ 8K（非思考），reasoning_effort=max 时 128K",
            "思考模式下 temperature / presence_penalty / frequency_penalty 不生效；top_p 最小 0.95",
            "带 tools 时必须回传历史 reasoning_content，否则工具链路断",
        ),
    ),
    ModelPreset(
        family="deepseek-v4-pro",
        display_name="DeepSeek V4 Pro（2026-10-08 下线）",
        context_window=1_048_576,
        capabilities={
            "coding": 9.0, "reasoning": 9.5, "tool_use": 9.0, "vision": 0.0,
            "long_context": 10.0, "structured_output": 9.0, "speed": 7.0, "cost": 9.0,
        },
        input_price=0.55, output_price=2.20,
        description="旗舰推理档，已下线，过渡期重定向到 deepseek-flash",
        providers=("sensenova",),
        spec_source="official",
    ),
    ModelPreset(
        family="glm-5.2",
        display_name="GLM-5.2",
        # 智谱官方 docs.bigmodel.cn + 商汤文档：上下文 1M；默认 max_tokens 65536，最大 131072
        context_window=1_048_576,
        capabilities={
            "coding": 9.5, "reasoning": 9.0, "tool_use": 8.5, "vision": 0.0,
            "long_context": 10.0, "structured_output": 8.5, "speed": 7.0, "cost": 9.0,
        },
        input_price=1.00, output_price=4.00,
        description="智谱旗舰（长程 Coding 与推理）",
        providers=("sensenova", "nvidia"),
        max_output_tokens=65_536,
        max_output_tokens_max=131_072,
        spec_source="official",
        # 档位最宽，none/minimal/low/medium/high/xhigh/max，默认 max。
        # thinking.type="disabled" 会报错，关思考只能 reasoning_effort="none"。
        reasoning_efforts=("none", "minimal", "low", "medium", "high", "xhigh", "max"),
        reasoning_effort_default="max",
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "默认 max_tokens 65536，最大 131072",
            "thinking.type 不支持 disabled，关思考只能 reasoning_effort=\"none\"",
            "temperature 默认 1.0 / top_p 默认 0.95，建议只调其中一个",
        ),
    ),
    ModelPreset(
        family="kimi-k3",
        display_name="Kimi K3",
        # 1M 上下文；max_completion_tokens 默认 131072，上限 1024*1024 - prompt_tokens
        context_window=1_048_576,
        capabilities={
            "coding": 9.5, "reasoning": 9.5, "tool_use": 9.0, "vision": 9.5,
            "long_context": 10.0, "structured_output": 8.5, "speed": 6.0, "cost": 9.0,
        },
        input_price=2.78, output_price=13.89,
        description="Kimi 旗舰（原生视觉 + 深度推理）· 商汤口径",
        providers=("sensenova",),
        provider="sensenova",
        max_output_tokens=131_072,
        max_output_tokens_max=1_048_576,
        spec_source="official",
        # 商汤文档：low/medium/high/max，默认 max。
        reasoning_efforts=("low", "medium", "high", "max"),
        reasoning_effort_default="max",
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "max_completion_tokens 默认 131072，上限 1024*1024 - prompt_tokens（不是 max_tokens）",
            "temperature 固定 1、top_p 固定 0.95、presence/frequency_penalty 固定 0，传其他值会报错",
            "图片只收 Base64（Data URL），不支持公网 URL",
        ),
    ),
    # 月之暗面官方（platform.kimi.com/models-overview）：kimi-k3 **没有 medium**，
    # 只有 low/high/max。跟商汤词表不一样——所以按供应商拆，别混用。
    ModelPreset(
        family="kimi-k3",
        display_name="Kimi K3",
        context_window=1_048_576,
        capabilities={
            "coding": 9.5, "reasoning": 9.5, "tool_use": 9.0, "vision": 9.5,
            "long_context": 10.0, "structured_output": 8.5, "speed": 6.0, "cost": 9.0,
        },
        description="Kimi 旗舰 · 月之暗面官方口径",
        providers=("moonshot",),
        provider="moonshot",
        max_output_tokens=131_072,
        max_output_tokens_max=1_048_576,
        spec_source="official",
        reasoning_efforts=("low", "high", "max"),
        reasoning_effort_default="max",
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "max_completion_tokens 默认 131072，最大 1048576",
            "temperature 固定 1.0 / top_p 固定 0.95 / n 固定 1，均不可改",
            "thinking 可省略；显式设置时仅接受 {\"type\":\"enabled\",\"keep\":\"all\"}",
        ),
    ),
    ModelPreset(
        family="kimi-k2.6",
        display_name="Kimi K2.6",
        # platform.kimi.com：上下文 256K；max 输出 256*1024 - prompt_tokens
        context_window=262_144,
        capabilities={
            "coding": 8.5, "reasoning": 8.5, "tool_use": 8.5, "vision": 9.0,
            "long_context": 8.0, "structured_output": 8.0, "speed": 8.0, "cost": 9.0,
        },
        input_price=1.40, output_price=5.60,
        description="Kimi 上一代旗舰",
        providers=("nvidia", "moonshot"),
        max_output_tokens_max=262_144,
        spec_source="official",
    ),
    # --- 阶跃 StepFun（platform.stepfun.com，2026-10-23 核对）----------------- #
    # step-5-preview：上下文 1M；最大输出 **64k**（API 文档口径；模型卡写 1M 不一致，
    # 按 API 文档）；reasoning_effort 仅 low/medium/high；max_tokens 默认 INF。
    ModelPreset(
        family="step-5-preview",
        display_name="Step 5 Preview",
        context_window=1_000_000,
        capabilities={
            "coding": 8.5, "reasoning": 8.5, "tool_use": 8.0, "vision": 10.0,
            "long_context": 10.0, "structured_output": 8.0, "speed": 5.5, "cost": 7.0,
        },
        input_price=1.00, output_price=2.70,
        description="阶跃旗舰预览版：1M 上下文 + 图像/视频 + 思考模式",
        providers=("stepfun",),
        max_output_tokens=65_536,
        max_output_tokens_max=65_536,
        spec_source="official",
        reasoning_efforts=("low", "medium", "high"),
        reasoning_effort_default="",
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "max_tokens 默认 INF（不设就没上界，直到 64k 顶）——务必显式设预算",
            "reasoning_effort 只有 low/medium/high；Chat 用 reasoning_effort，"
            "Messages 用 output_config.effort，传错名会被静默忽略",
            "输出计费含思考过程",
        ),
    ),
    ModelPreset(
        family="step-3.7-flash",
        display_name="Step 3.7 Flash",
        # platform.stepfun.com：256K 上下文；max_tokens 范围 1~131072
        context_window=262_144,
        capabilities={
            "coding": 8.0, "reasoning": 8.0, "tool_use": 8.0, "vision": 10.0,
            "long_context": 8.0, "structured_output": 8.0, "speed": 9.0, "cost": 9.0,
        },
        input_price=0.20, output_price=1.15,
        description="阶跃速度杯：256K 上下文 + 图像/视频 + 三档思考",
        providers=("stepfun",),
        provider="stepfun",
        max_output_tokens=4_096,
        max_output_tokens_max=131_072,
        spec_source="official",
        reasoning_efforts=("low", "medium", "high"),
        reasoning_effort_default="medium",
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "reasoning_effort 三档 low/medium/high；Chat 用 reasoning_effort，"
            "Messages 用 output_config.effort",
            "max_tokens 范围 1~131072，思考 token 计入其中",
            "支持图像/视频输入；JSON Mode 与 Schema 结构化输出",
        ),
    ),
    ModelPreset(
        family="step-3.5-flash",
        display_name="Step 3.5 Flash",
        # platform.stepfun.com：256K 上下文，196B MoE（激活 11B）
        context_window=262_144,
        capabilities={
            "coding": 7.5, "reasoning": 7.5, "tool_use": 7.5, "vision": 0.0,
            "long_context": 8.0, "structured_output": 7.5, "speed": 9.0, "cost": 9.0,
        },
        description="阶跃上一代速度杯：256K 上下文，纯文本，196B MoE",
        providers=("stepfun",),
        provider="stepfun",
        spec_source="official",
        # 官方 Step Plan 文档：step-3.5-flash-2603 仅 low/high；标准版档位待核对
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "196B 总参 / 11B 激活，Sparse MoE，面向 agent 与 coding",
            "思考档位：3.5-flash-2603 仅 low/high，三档版见 3.7-flash",
        ),
    ),
    # --- 通义 Qwen（qwen.ai 官方博客 / ModelScope）--------------------------- #
    # 原生 262144，YaRN 可扩到 1M。支持 enable_thinking / preserve_thinking / reasoning_effort。
    # 推荐输出：推理 262144 + 正文 131072（1M 内）。
    ModelPreset(
        family="qwen3.8-flash-next",
        display_name="Qwen3.8 Flash Next",
        context_window=262_144,
        capabilities={
            "coding": 8.0, "reasoning": 8.0, "tool_use": 8.5, "vision": 0.0,
            "long_context": 8.0, "structured_output": 8.5, "speed": 9.0, "cost": 9.5,
        },
        input_price=0.40, output_price=1.20,
        description="通义新一代轻量档（原生 256K，可 YaRN 扩 1M）",
        providers=("modelscope",),
        provider="modelscope",
        max_output_tokens=131_072,
        max_output_tokens_max=262_144,
        spec_source="official",
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "默认思考模式；enable_thinking / preserve_thinking / reasoning_effort 三参数控思考",
            "思考模式采样推荐 temperature=1.0 top_p=0.95 top_k=20；非思考 0.7/0.80/20",
            "多轮 agent 降低推理强度不一定省总时间——失败重试会吃掉收益",
            "长文超 256K 用 YaRN 扩展，静态 YaRN 对短文有精度代价",
        ),
    ),
    ModelPreset(
        family="qwen38-flash-next",
        display_name="Qwen3.8 Flash Next",
        context_window=262_144,
        capabilities={
            "coding": 7.5, "reasoning": 7.5, "tool_use": 8.0, "vision": 0.0,
            "long_context": 8.0, "structured_output": 8.0, "speed": 9.0, "cost": 9.5,
        },
        input_price=0.40, output_price=1.20,
        description="魔搭社区每日免费额度，国内直连",
        providers=("modelscope",),
        provider="modelscope",
        max_output_tokens=131_072,
        max_output_tokens_max=262_144,
        spec_source="official",
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "默认思考模式；enable_thinking / preserve_thinking / reasoning_effort 控思考",
            "思考模式采样推荐 temperature=1.0 top_p=0.95 top_k=20",
        ),
    ),
    # --- NVIDIA（build.nvidia.com / NIM）------------------------------------ #
    # GLM-5.3 on NVIDIA：context 1,048,576；reasoning_effort **仅 low/high/max**，
    # 默认 max——与商汤 GLM-5.2 的 7 档词表不一样，所以必须按供应商拆。
    ModelPreset(
        family="glm-5.3",
        display_name="GLM-5.3",
        context_window=1_048_576,
        capabilities={
            "coding": 9.5, "reasoning": 9.0, "tool_use": 8.5, "vision": 0.0,
            "long_context": 10.0, "structured_output": 8.5, "speed": 6.5, "cost": 9.5,
        },
        input_price=1.00, output_price=4.00,
        description="智谱旗舰（NVIDIA 上新）· NIM 口径",
        providers=("nvidia",),
        provider="nvidia",
        spec_source="official",
        reasoning_efforts=("low", "high", "max"),
        reasoning_effort_default="max",
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "NVIDIA modelcard：reasoning_effort 仅 low/high/max，默认 max（不是商汤那套 7 档）",
            "1,048,576 上下文，DSA 稀疏注意力；支持 function/tool calling",
            "chat template 的 clear_thinking 默认 false",
        ),
    ),
    # 商汤渠道也上了 GLM-5.3：词表/限制与 NVIDIA 口径不同（官方文档
    # platform.sensenova.cn/docs，2026-12-18 构建、2026-12-22 核对）。
    ModelPreset(
        family="glm-5.3",
        display_name="GLM-5.3",
        context_window=1_048_576,
        capabilities={
            "coding": 9.5, "reasoning": 9.0, "tool_use": 8.5, "vision": 0.0,
            "long_context": 10.0, "structured_output": 8.5, "speed": 6.5, "cost": 9.5,
        },
        input_price=1.00, output_price=4.00,
        description="智谱新一代旗舰（长程 Coding / Agent）· 商汤口径，思考不可关",
        providers=("sensenova",),
        provider="sensenova",
        max_output_tokens=65_536,
        max_output_tokens_max=131_072,
        spec_source="official",
        # 官方文档：思考始终开启（thinking.type 只接受 enabled，传 disabled 会失败）；
        # reasoning_effort 只接受 low / high / max，默认 max。
        reasoning_efforts=("low", "high", "max"),
        reasoning_effort_default="max",
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "上下文 1M；max_tokens 默认 65536，范围 [1, 131072]",
            "思考始终开启（thinking.type 只接受 enabled，传 disabled 会失败）；"
            "reasoning_effort 只有 low/high/max，默认 max",
            "tools 最多 128 个；response_format 仅 json_object",
        ),
        docs_checked_at="2026-12-22",
    ),
    ModelPreset(
        family="glm-5.3-flash",
        display_name="GLM-5.3 Flash",
        context_window=256_000,
        capabilities={
            "coding": 8.5, "reasoning": 8.5, "tool_use": 8.5, "vision": 0.0,
            "long_context": 8.0, "structured_output": 8.5, "speed": 9.0, "cost": 10.0,
        },
        input_price=0.30, output_price=1.20,
        description="GLM-5.3 的速度杯",
        providers=("nvidia",),
        provider="nvidia",
        spec_source="estimated",
        supports_tools=True,
    ),
    # NVIDIA 官方称 native 1M；NIM 目录实测 262,144——两者冲突，按 NIM 目录写，
    # 用「预估」标注。支持 reasoning_effort（NIM supported_parameters 已列）。
    ModelPreset(
        family="nemotron-3-super",
        display_name="Nemotron 3 Super",
        context_window=262_144,
        capabilities={
            "coding": 7.0, "reasoning": 7.5, "tool_use": 7.5, "vision": 0.0,
            "long_context": 8.0, "structured_output": 7.0, "speed": 7.0, "cost": 8.0,
        },
        input_price=0.09, output_price=0.45,
        description="NVIDIA 免费额度兜底（120B MoE / 12B 激活）",
        providers=("nvidia",),
        provider="nvidia",
        spec_source="estimated",
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "NIM supported_parameters 含 reasoning_effort / reasoning / structured_output / tools",
            "上下文：官方博客称 native 1M，NIM 目录标 262,144——以实际接入端点为准",
            "Mamba-Transformer 混合 MoE，120B 总参 / 12B 激活",
        ),
    ),
    # --- 华为云 MaaS（ModelArts Studio，区域固定西南-贵阳一）---------------- #
    # 规格来源（2026-11-11 核对，全部官方口径）：
    #   长度/能力   → 官方 Model List（model_list_0001，更新于 2026-10-28）+
    #                各模型产品页（贵州备案号 = 贵阳一）
    #   价格        → 官方计费说明 price-maas-0002（¥/百万 tokens，忙 08:00-20:59 /
    #                闲 21:00-07:59 两档；下表按 ¥7.1/$ 折算成美元，闲时约半价）
    #   effort 词表 → 官方《Anthropic兼容接口》model-call-022
    #   下线时间    → 官方下线公告 bulletin-maas-0002（西南-贵阳一）
    # 实测（2026-11-11，已开通账号）：deepseek-v4.1-flash-1017 的
    #   reasoning_effort none/low/high/max 全 200；medium 被上游按官方映射
    #   （low/medium → high）收下；非法值 400 ModelArts.81001。
    # ⚠ 目录里 ArkTS-SPARK 的 id 带**点**（glm.5.2-arkts-spark）：官方文档写连字符，
    #   但实测连字符 404「Invalid model」、带点 403「未开通」——以目录 id 为准。
    # ⚠ 华为云 2026-11 下线潮（贵阳一）：kimi-k2.6 已于 11-08 下线（目录里本来就没有）；
    #   glm-5.1 于 11-16 下线；deepseek-v4.1-flash（非 1017）/ deepseek-v4-flash /
    #   openPangu 全系于 11-30 下线。**别把下线模型加进链路**，要加就加 1017 版。
    ModelPreset(
        family="deepseek-v4.1-flash-1017",
        display_name="DeepSeek V4.1 Flash 1017",
        # 官方 Model List：上下文 1M / 最大输入 1M / 最大输出 384K / 最大思维链 96K
        context_window=1_048_576,
        capabilities={
            "coding": 9.0, "reasoning": 9.0, "tool_use": 9.0, "vision": 9.0,
            "long_context": 10.0, "structured_output": 9.0, "speed": 9.0, "cost": 10.0,
        },
        # ¥2/¥8（时段1，缓存命中 ¥0.2）÷7.1；闲时 ¥1/¥4
        input_price=0.28, output_price=1.13,
        description="华为云 MaaS 的 V4.1 Flash 1017 版，多模态 + 前缀续写",
        providers=("HW",),
        provider="HW",
        max_output_tokens_max=393_216,
        spec_source="official",
        # 官方 effort 词表 none/low/high/max，默认 high（四档实测全 200）
        reasoning_efforts=("none", "low", "high", "max"),
        reasoning_effort_default="high",
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "上下文 1M、最大输出 384K、最大思维链 96K；支持图片理解（公网 URL / Base64，≤600 张）",
            "reasoning_effort 实测 none/low/high/max 全 200；medium 上游按官方映射收为 high；非法值 400",
            "价格（时段1）：输入 ¥2、输出 ¥8、缓存命中输入 ¥0.2 每百万 tokens；闲时（21:00-07:59）¥1/¥4",
            "默认限流 TPM 200 万 / RPM 100；支持前缀续写 + 前缀缓存",
        ),
    ),
    ModelPreset(
        family="deepseek-v4.1-flash",
        display_name="DeepSeek V4.1 Flash（2026-11-30 下线 → 1017 版）",
        # 官方 Model List：同为 1M / 384K；该版 reasoning_effort **没有 none**
        context_window=1_048_576,
        capabilities={
            "coding": 9.0, "reasoning": 9.0, "tool_use": 9.0, "vision": 9.0,
            "long_context": 10.0, "structured_output": 9.0, "speed": 9.0, "cost": 10.0,
        },
        input_price=0.28, output_price=1.13,
        description="华为云 MaaS V4.1 Flash 旧版（20260910），11-30 下线",
        providers=("HW",),
        provider="HW",
        max_output_tokens_max=393_216,
        spec_source="official",
        # 官方文档该版只有 low/high/max——没有 none，思考关不掉（与 1017 版的差别）
        reasoning_efforts=("low", "high", "max"),
        reasoning_effort_default="high",
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "上下文 1M、最大输出 384K、最大思维链 96K；支持图片理解",
            "reasoning_effort 只有 low/high/max（无 none，关不掉思考）；默认 high",
            "价格同 1017 版（时段1 输入 ¥2/输出 ¥8，闲时 ¥1/¥4）；默认限流 TPM 100 万 / RPM 100",
            "⚠ 2026-11-30 00:00 下线（ bulletin-maas-0002），继任 deepseek-v4.1-flash-1017",
        ),
    ),
    ModelPreset(
        family="deepseek-v4-flash",
        display_name="DeepSeek V4 Flash（2026-11-30 下线 → 1017 版）",
        # 官方 Model List：上下文 1M / 最大输出 384K / 最大思维链 96K
        context_window=1_048_576,
        capabilities={
            "coding": 8.5, "reasoning": 8.5, "tool_use": 9.0, "vision": 0.0,
            "long_context": 10.0, "structured_output": 9.0, "speed": 9.5, "cost": 9.5,
        },
        # ¥2/¥4（时段1）÷7.1；闲时 ¥1.4/¥2.8
        input_price=0.28, output_price=0.56,
        description="华为云 MaaS V4 Flash（上一代），11-30 下线",
        providers=("HW",),
        provider="HW",
        max_output_tokens_max=393_216,
        spec_source="official",
        # DeepSeek-V4 系列官方词表只有 high/max，默认 high
        reasoning_efforts=("high", "max"),
        reasoning_effort_default="high",
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "上下文 1M、最大输出 384K；官方 Model List 未列图片理解",
            "（计费说明却写它「支持图像理解」——两份官方口径冲突，以更新的 Model List 为准）",
            "reasoning_effort 只有 high/max（DeepSeek-V4 系列口径），默认 high",
            "价格（时段1）：输入 ¥2、输出 ¥4 每百万 tokens；闲时 ¥1.4/¥2.8",
            "默认限流 TPM 60 万 / RPM 15（比 1017 版紧得多）；⚠ 2026-11-30 下线，继任 1017 版",
        ),
    ),
    ModelPreset(
        family="glm-5.3",
        display_name="GLM-5.3",
        # 官方 Model List：1M / 最大输入 1M / 最大输出 128K / 最大思维链 128K
        context_window=1_048_576,
        capabilities={
            "coding": 9.5, "reasoning": 9.0, "tool_use": 8.5, "vision": 0.0,
            "long_context": 10.0, "structured_output": 8.5, "speed": 6.5, "cost": 9.5,
        },
        # ¥8/¥28（缓存命中 ¥2）÷7.1
        input_price=1.13, output_price=3.94,
        description="智谱旗舰（743B MoE）· 华为云口径，思考不可关",
        providers=("HW",),
        provider="HW",
        max_output_tokens_max=131_072,
        spec_source="official",
        # 官方 effort 词表 low/high/max，默认 max；官方明写「思考不可关闭」——没有 none
        reasoning_efforts=("low", "high", "max"),
        reasoning_effort_default="max",
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "上下文 1M、最大输出 128K、最大思维链 128K",
            "reasoning_effort 只有 low/high/max，默认 max；**深度思考不可关闭**（官方原话）",
            "价格（无忙闲时）：输入 ¥8、输出 ¥28、缓存命中输入 ¥2 每百万 tokens",
            "默认限流 TPM 200 万 / RPM 100；支持前缀缓存",
        ),
    ),
    ModelPreset(
        family="glm-5.2",
        display_name="GLM-5.2",
        # 官方 Model List：1M / 最大输入 1M / 最大输出 128K / 最大思维链 64K
        context_window=1_048_576,
        capabilities={
            "coding": 9.5, "reasoning": 9.0, "tool_use": 8.5, "vision": 0.0,
            "long_context": 10.0, "structured_output": 8.5, "speed": 7.0, "cost": 9.0,
        },
        # ¥8/¥28（时段1）÷7.1；时段2 ¥5.6/¥19.6
        input_price=1.13, output_price=3.94,
        description="智谱上一代旗舰（长程 Coding）· 华为云口径",
        providers=("HW",),
        provider="HW",
        max_output_tokens_max=131_072,
        spec_source="official",
        # 与商汤同族词表一致：七档，默认 max
        reasoning_efforts=("none", "minimal", "low", "medium", "high", "xhigh", "max"),
        reasoning_effort_default="max",
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "上下文 1M、最大输出 128K、最大思维链 64K",
            "reasoning_effort 七档，默认 max；上游把 xhigh 映射为 max、low/medium 映射为 high",
            "价格（时段1）：输入 ¥8、输出 ¥28 每百万 tokens；时段2 ¥5.6/¥19.6",
            "默认限流 TPM 100 万 / RPM 100",
        ),
    ),
    ModelPreset(
        family="glm-5.1",
        display_name="GLM-5.1（2026-11-16 下线 → GLM-5.3）",
        # 官方 Model List：198K / 最大输入 192K / 最大输出 128K / 最大思维链 96K
        context_window=202_752,
        capabilities={
            "coding": 9.0, "reasoning": 8.5, "tool_use": 8.5, "vision": 0.0,
            "long_context": 8.0, "structured_output": 8.0, "speed": 7.5, "cost": 8.5,
        },
        # ¥6/¥24（<32K，时段1）÷7.1
        input_price=0.85, output_price=3.38,
        description="GLM-5.1（198K），华为云 11-16 下线",
        providers=("HW",),
        provider="HW",
        max_output_tokens_max=131_072,
        spec_source="official",
        # 官方 effort 文档未列 GLM-5.1（只列了 GLM-5.2/5.3/ArkTS-SPARK）——不猜，留空
        reasoning_efforts=(),
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "上下文 198K、最大输入 192K、最大输出 128K、最大思维链 96K",
            "reasoning_effort 词表官方没写（Model List 只说「思考可配置」）——需要时在表单手填",
            "价格按时段 + 长度分档（每百万 tokens）：<32K 时段1 ¥6/¥24、时段2 ¥4.2/¥16.8；",
            "≥32K 时段1 ¥8/¥28、时段2 ¥5.6/¥19.6",
            "⚠ 2026-11-16 00:00 下线（ bulletin-maas-0002），继任 GLM-5.3",
        ),
    ),
    ModelPreset(
        # ⚠ family 带点不是笔误：华为目录里这个 id 就是 glm.5.2-arkts-spark，
        # 官方文档写的连字符版实测 404「Invalid model」。
        family="glm.5.2-arkts-spark",
        display_name="GLM-5.2 ArkTS Spark",
        # 官方产品页：198K / 最大输入 192K / 最大输出 128K / 最大思维链 128K
        context_window=202_752,
        capabilities={
            "coding": 9.5, "reasoning": 8.5, "tool_use": 8.5, "vision": 0.0,
            "long_context": 8.0, "structured_output": 8.0, "speed": 7.5, "cost": 8.5,
        },
        # ¥9.6/¥33.6（缓存命中 ¥2.4）÷7.1
        input_price=1.35, output_price=4.73,
        description="GLM-5.2 鸿蒙 ArkTS 专项增训（198K）",
        providers=("HW",),
        provider="HW",
        max_output_tokens_max=131_072,
        spec_source="official",
        # 官方 effort 文档把 ArkTS-SPARK 与 GLM-5.2 并列：七档，默认 max
        reasoning_efforts=("none", "minimal", "low", "medium", "high", "xhigh", "max"),
        reasoning_effort_default="max",
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "上下文 198K、最大输入 192K、最大输出 128K、最大思维链 128K",
            "reasoning_effort 七档，默认 max；上游把 xhigh 映射为 max、low/medium 映射为 high",
            "价格（无忙闲时）：输入 ¥9.6、输出 ¥33.6、缓存命中输入 ¥2.4 每百万 tokens",
            "默认限流 TPM 100 万 / RPM 100；⚠ 调用 id 必须带点（glm.5.2-arkts-spark）",
        ),
    ),
    ModelPreset(
        family="openpangu-2.0-pro",
        display_name="openPangu 2.0 Pro（2026-11-30 下线 → GLM-5.3）",
        # 官方产品页：512K / 最大输入 500K / 最大输出 128K / 最大思维链 64K
        context_window=524_288,
        capabilities={
            "coding": 7.5, "reasoning": 8.0, "tool_use": 8.0, "vision": 0.0,
            "long_context": 9.0, "structured_output": 8.0, "speed": 6.5, "cost": 8.5,
        },
        # ¥3.2/¥14.5（<32K）÷7.1；≥32K ¥4.8/¥17.6
        input_price=0.45, output_price=2.04,
        description="华为自研盘古（505B MoE / 18B 激活），512K 上下文",
        providers=("HW",),
        provider="HW",
        max_output_tokens_max=131_072,
        spec_source="official",
        # 官方 effort 文档未列 openPangu（Model List 只说「深度思考可配置」）——不猜
        reasoning_efforts=(),
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "上下文 512K、最大输入 500K、最大输出 128K、最大思维链 64K",
            "reasoning_effort 词表官方没写（思考模式可关闭，但档位未公布）——需要时在表单手填",
            "价格按长度分档：<32K 输入 ¥3.2/输出 ¥14.5，≥32K ¥4.8/¥17.6（每百万 tokens，无忙闲时）",
            "默认限流 TPM 100 万 / RPM 100；⚠ 2026-11-30 下线，官方建议换 GLM-5.3",
        ),
    ),
    ModelPreset(
        family="openpangu-2.0-flash",
        display_name="openPangu 2.0 Flash（2026-11-30 下线 → 1017 版）",
        # 官方产品页：512K / 最大输入 500K / 最大输出 128K / 最大思维链 64K
        context_window=524_288,
        capabilities={
            "coding": 7.0, "reasoning": 7.5, "tool_use": 8.0, "vision": 0.0,
            "long_context": 9.0, "structured_output": 8.0, "speed": 8.5, "cost": 9.5,
        },
        # ¥0.8/¥1.6 ÷7.1
        input_price=0.11, output_price=0.23,
        description="盘古速度杯（92B MoE / 6B 激活），512K 上下文",
        providers=("HW",),
        provider="HW",
        max_output_tokens_max=131_072,
        spec_source="official",
        reasoning_efforts=(),
        supports_tools=True,
        supports_structured_output=True,
        spec_notes=(
            "上下文 512K、最大输入 500K、最大输出 128K、最大思维链 64K",
            "reasoning_effort 词表官方没写（思考模式可关闭）——需要时在表单手填",
            "价格（无忙闲时）：输入 ¥0.8、输出 ¥1.6 每百万 tokens（全家桶最便宜）",
            "默认限流 TPM 100 万 / RPM 100；⚠ 2026-11-30 下线，官方建议换 DeepSeek-V4.1-Flash-1017",
        ),
    ),
    # --- DeepSeek V4.1 Flash：通用口径（2026-12-22 对照官方文档）------------- #
    # DeepSeek 于 2026-12-14 把 V4.1 Flash 迭代到 1214 版。商汤公告 id 仍是
    # deepseek-flash（见上方商汤条目），华为/魔搭/AMD 则用带版本日期或裸名的 id；
    # 这里补上不绑定供应商的条目，避免别家只能借用 HW 那条「11-30 下线」的文案。
    _deepseek_v41_preset(
        "deepseek-v4.1-flash",
        "DeepSeek V4.1 Flash",
        "DeepSeek V4.1 Flash（1214 版）：多模态通用主力，1M 上下文",
        providers=("modelscope", "AMD", "HW"),
    ),
    _deepseek_v41_preset(
        "deepseek-v4.1-flash-1214",
        "DeepSeek V4.1 Flash 1214",
        "DeepSeek V4.1 Flash 1214 版：多模态（文本/图片/视频）、1M 上下文",
        providers=("modelscope",),
        notes=("2026-12-14 发布的 1214 版；魔搭 id 为 deepseek-ai/DeepSeek-V4.1-Flash-1214",),
    ),
    _deepseek_v41_preset(
        "deepseek-v4.1-flash-1017",
        "DeepSeek V4.1 Flash 1017（上一代）",
        "DeepSeek V4.1 Flash 1017 版（上一代，2026-12-14 起由 1214 接替）",
        providers=("modelscope", "HW"),
        notes=("1017 版为上一代，2026-12-14 起 DeepSeek 已更新到 1214 版",),
    ),
    # --- AMD Token Factory（developer.amd.com.cn/radeon/api/v1，2026-12-22 核对）#
    # 目录事实（context_length / 模态 / 工具 / 思考）全部来自当天 /v1/models；
    # 计费单位是 pts（不是美元），所以不写进 input_price（表单牌价只认 $/Mtok），
    # 放在 spec_notes 里避免把 pts 当美元展示。
    _amd_preset(
        "clef", "Clef", 0,
        "AMD Model Ops 动态辅助路由服务（decision 输出，非对话模型）",
        capabilities={"coding": 0.0, "reasoning": 0.0, "tool_use": 0.0, "vision": 0.0,
                      "long_context": 0.0, "structured_output": 0.0, "speed": 0.0, "cost": 0.0},
        tools=False, reasoning=False,
        spec_notes=("非对话模型：输出类型 decision，不能加入对话/别名链路",
                    "目录未提供上下文长度；计费输入 0.035 pts 每百万 tokens"),
    ),
    _amd_preset(
        "d3", "d3", 0,
        "AMD Model Ops 动态辅助路由服务（decision 输出，非对话模型）",
        capabilities={"coding": 0.0, "reasoning": 0.0, "tool_use": 0.0, "vision": 0.0,
                      "long_context": 0.0, "structured_output": 0.0, "speed": 0.0, "cost": 0.0},
        tools=False, reasoning=False,
        spec_notes=("非对话模型：输出类型 decision，不能加入对话/别名链路",
                    "目录未提供上下文长度；计费输入 0.035 pts 每百万 tokens"),
    ),
    _amd_preset(
        "d3-flash", "d3-flash", 0,
        "AMD Model Ops 动态辅助路由服务（decision 输出，非对话模型）",
        capabilities={"coding": 0.0, "reasoning": 0.0, "tool_use": 0.0, "vision": 0.0,
                      "long_context": 0.0, "structured_output": 0.0, "speed": 0.0, "cost": 0.0},
        tools=False, reasoning=False,
        spec_notes=("非对话模型：输出类型 decision，不能加入对话/别名链路",
                    "目录未提供上下文长度；计费输入 0.035 pts 每百万 tokens"),
    ),
    _amd_preset(
        "deepseek-v4.1-flash", "DeepSeek V4.1 Flash", 1_048_576,
        "DeepSeek V4.1 Flash · AMD Token Factory（1M 上下文，多模态，支持工具与思考）",
        capabilities={"coding": 9.0, "reasoning": 9.0, "tool_use": 9.0, "vision": 9.0,
                      "long_context": 10.0, "structured_output": 9.0, "speed": 9.0, "cost": 10.0},
        reasoning_efforts=("none", "low", "high", "max"),
        reasoning_effort_default="high",
        reasoning_effort_aliases={"minimal": "low", "medium": "high", "xhigh": "high", "ultra": "max"},
        spec_notes=("上下文 1M、图片输入、工具调用、reasoning_effort（目录实测）",
                    "计费输入 0.28 / 输出 0.56 pts 每百万 tokens（免费额度每日刷新）"),
    ),
    _amd_preset(
        "deepseek-v4-flash", "DeepSeek V4 Flash", 1_048_576,
        "DeepSeek V4 Flash（上一代）· AMD Token Factory（1M 上下文，纯文本，支持工具与思考）",
        capabilities={"coding": 8.5, "reasoning": 8.5, "tool_use": 9.0, "vision": 0.0,
                      "long_context": 10.0, "structured_output": 9.0, "speed": 9.0, "cost": 10.0},
        reasoning_efforts=("high", "max"),
        reasoning_effort_default="high",
        spec_notes=("上下文 1M、纯文本、工具调用、reasoning_effort（目录实测）",
                    "计费输入 0.14 / 输出 0.28 pts 每百万 tokens"),
    ),
    _amd_preset(
        "gemma-4-31b-it", "Gemma 4 31B", 262_144,
        "Gemma 4 31B 指令微调版 · AMD Token Factory（256K 上下文，多模态）",
        capabilities={"coding": 7.5, "reasoning": 7.5, "tool_use": 7.5, "vision": 8.5,
                      "long_context": 8.0, "structured_output": 8.0, "speed": 8.0, "cost": 9.5},
        spec_notes=("上下文 256K、图片输入、工具调用（目录实测）",
                    "计费输入 0.035 / 输出 0.07 pts 每百万 tokens"),
    ),
    _amd_preset(
        "glm-5.3-flash", "GLM-5.3 Flash", 262_144,
        "GLM-5.3 速度杯 · AMD Token Factory（256K 上下文，多模态，支持工具与思考）",
        capabilities={"coding": 8.5, "reasoning": 8.5, "tool_use": 8.5, "vision": 8.0,
                      "long_context": 8.0, "structured_output": 8.5, "speed": 9.0, "cost": 10.0},
        spec_notes=("上下文 256K、图片输入、工具调用、reasoning_effort（目录实测）",
                    "计费输入 0.14 / 输出 0.28 pts 每百万 tokens"),
    ),
    _amd_preset(
        "hy4-flash", "Hy4 Flash", 1_048_320,
        "混元 Hy4 Flash 轻量档 · AMD Token Factory（约 1M 上下文，多模态）",
        capabilities={"coding": 8.0, "reasoning": 8.0, "tool_use": 8.0, "vision": 8.0,
                      "long_context": 10.0, "structured_output": 8.0, "speed": 9.0, "cost": 9.5},
        spec_notes=("上下文 1,048,320、图片输入、工具调用、reasoning_effort（目录实测）",
                    "计费输入 0.14 / 输出 0.28 pts 每百万 tokens"),
    ),
    _amd_preset(
        "mimo-v2.6-flash", "MiMo V2.6 Flash", 1_048_576,
        "小米 MiMo V2.6 Flash · AMD Token Factory（1M 上下文，多模态）",
        capabilities={"coding": 8.0, "reasoning": 8.0, "tool_use": 8.0, "vision": 8.0,
                      "long_context": 10.0, "structured_output": 8.0, "speed": 9.0, "cost": 9.5},
        spec_notes=("上下文 1M、图片输入、工具调用、reasoning_effort（目录实测）",
                    "计费输入 0.14 / 输出 0.28 pts 每百万 tokens"),
    ),
    _amd_preset(
        "minicpm5-2b", "MiniCPM5 2B", 131_072,
        "面壁 MiniCPM5 2B 小参数模型 · AMD Token Factory（128K 上下文，纯文本）",
        capabilities={"coding": 6.0, "reasoning": 6.0, "tool_use": 6.5, "vision": 0.0,
                      "long_context": 6.0, "structured_output": 6.5, "speed": 9.5, "cost": 10.0},
        spec_notes=("上下文 128K、纯文本、工具调用（目录实测）",
                    "计费输入 0.035 / 输出 0.07 pts 每百万 tokens"),
    ),
    _amd_preset(
        "minicpm-v-4.7-1b", "MiniCPM-V 4.7 1B", 200_000,
        "面壁 MiniCPM-V 4.7 1B 端侧多模态 · AMD Token Factory（200K 上下文）",
        capabilities={"coding": 5.5, "reasoning": 5.5, "tool_use": 5.5, "vision": 8.0,
                      "long_context": 6.0, "structured_output": 6.0, "speed": 9.5, "cost": 10.0},
        spec_notes=("上下文 200K、图片输入、工具调用（目录实测）",
                    "计费输入 0.035 / 输出 0.07 pts 每百万 tokens"),
    ),
    _amd_preset(
        "minicpm-v-4.7-35b-a3b", "MiniCPM-V 4.7 35B-A3B", 262_144,
        "面壁 MiniCPM-V 4.7 35B-A3B 多模态 · AMD Token Factory（256K 上下文）",
        capabilities={"coding": 7.5, "reasoning": 7.5, "tool_use": 7.5, "vision": 8.5,
                      "long_context": 8.0, "structured_output": 7.5, "speed": 8.5, "cost": 9.5},
        spec_notes=("上下文 256K、图片输入、工具调用（目录实测）",
                    "计费输入 0.035 / 输出 0.07 pts 每百万 tokens"),
    ),
    _amd_preset(
        "qwen3-embedding-8b", "Qwen3 Embedding 8B", 32_768,
        "Qwen3 Embedding 8B 向量模型（embedding 输出，非对话模型）",
        capabilities={"coding": 0.0, "reasoning": 0.0, "tool_use": 0.0, "vision": 0.0,
                      "long_context": 0.0, "structured_output": 0.0, "speed": 0.0, "cost": 0.0},
        tools=False, reasoning=False,
        spec_notes=("非对话模型：输出类型 embedding，不能加入对话/别名链路",
                    "官方上下文 32K；AMD 目录 context_length 报 0"),
    ),
    _amd_preset(
        "qwen3.8-27b", "Qwen3.8 27B", 262_144,
        "通义 Qwen3.8 27B 开源模型 · AMD Token Factory（256K 上下文，多模态）",
        capabilities={"coding": 8.5, "reasoning": 8.5, "tool_use": 8.5, "vision": 8.0,
                      "long_context": 8.0, "structured_output": 8.5, "speed": 7.5, "cost": 9.5},
        spec_notes=("上下文 256K、图片输入、工具调用、reasoning_effort（目录实测）",
                    "计费输入 0.035 / 输出 0.07 pts 每百万 tokens"),
    ),
    _amd_preset(
        "qwen3.8-flash-next", "Qwen3.8 Flash Next", 262_144,
        "通义 Qwen3.8 Flash Next 轻量档 · AMD Token Factory（256K 上下文，纯文本）",
        capabilities={"coding": 8.0, "reasoning": 8.0, "tool_use": 8.5, "vision": 0.0,
                      "long_context": 8.0, "structured_output": 8.5, "speed": 9.0, "cost": 9.5},
        spec_notes=("上下文 256K、纯文本、工具调用、reasoning_effort（目录实测）",
                    "计费输入 0.03666 / 输出 0.07333 pts 每百万 tokens"),
    ),
    _amd_preset(
        "qwen4-35b-a3b", "Qwen4 35B-A3B", 1_048_576,
        "通义 Qwen4 35B-A3B 开源模型 · AMD Token Factory（1M 上下文，多模态）",
        capabilities={"coding": 8.5, "reasoning": 8.5, "tool_use": 8.5, "vision": 8.0,
                      "long_context": 10.0, "structured_output": 8.5, "speed": 8.5, "cost": 9.5},
        spec_notes=("上下文 1M、图片输入、工具调用、reasoning_effort（目录实测）",
                    "计费输入 0.035 / 输出 0.07 pts 每百万 tokens"),
    ),
)

#: Exact match first, then longest-suffix match on the family name.
#: 同一 family 可以有多条（通用 + 各供应商）；匹配时供应商专属优先。
_BY_FAMILY: dict[str, list[ModelPreset]] = {}
for _p in _PRESETS:
    _BY_FAMILY.setdefault(_p.family, []).append(_p)


#: 思考强度档位从弱到强。``none`` 是「关思考」不是「最弱思考」，单独放最前。
EFFORT_RANK: dict[str, int] = {
    "none": 0,
    "minimal": 1, "极简": 1,
    "low": 2, "低": 2,
    "medium": 3, "中": 3,
    "high": 4, "高": 4,
    "xhigh": 5, "ultra": 5, "超高": 5,
    "max": 6, "extreme": 6, "极致": 6,
}


def highest_effort(efforts: tuple[str, ...] | list[str]) -> str:
    """从可选档位里挑思考强度最高的一档（运营者默认上最高档）。

    ``none``（关思考）永远不被当成「最高」——它没有思考强度。
    """
    candidates = [e for e in efforts if e and e.lower() != "none"]
    if not candidates:
        return ""
    return max(candidates, key=lambda e: EFFORT_RANK.get(e.lower(), -1))


def _normalize(model_id: str) -> str:
    """Strip a vendor prefix and lower-case: ``z-ai/glm-5.3`` -> ``glm-5.3``."""
    return model_id.split("/")[-1].strip().lower()


def match_preset(
    upstream_id: str, provider_id: str | None = None,
) -> ModelPreset | None:
    """Resolve an upstream model id to a preset.

    **供应商专属条目优先**：``preset_for("kimi-k3", "moonshot")`` 拿月之暗面词表
    （low/high/max），``preset_for("kimi-k3", "sensenova")`` 拿商汤词表
    （low/medium/high/max）。没传 provider 时用通用条目，都没有再退最长后缀。

    **绝不把别家供应商的专属条目套到当前供应商**（2026-12-22 修）：旧逻辑在
    既没有本家专属条目、也没有通用条目时回落 ``entries[0]``，于是 AMD 的
    ``DeepSeek-V4.1-Flash`` 命中了华为云专属条目，市场「说明」写着
    「华为云 MaaS V4.1 Flash 旧版（20260910），11-30 下线」；商汤的
    ``glm-5.3`` 顶着 NVIDIA 的说明。指定了 ``provider_id`` 时，专属条目只对
    自己的供应商生效；都不匹配就继续按后缀找通用条目，找不到返回 ``None``
    （由 ``preset_for`` 回落成诚实的「未收录」猜测）。
    """
    normalized = _normalize(upstream_id)
    entries = _BY_FAMILY.get(normalized)
    if entries:
        if provider_id:
            for item in entries:
                if item.provider == provider_id:
                    return item
        for item in entries:
            if item.provider is None:
                return item
        if provider_id is None:
            return entries[0]
    # Longest-suffix wins so "deepseek-v4-flash-0731" -> deepseek-v4-flash, not "v4".
    best: ModelPreset | None = None
    for family, items in _BY_FAMILY.items():
        if family == normalized:
            continue
        if not (
            normalized.endswith(family) or normalized.startswith(family)
        ):
            continue
        if best is not None and len(family) <= len(best.family):
            continue
        # 优先选匹配供应商的，其次通用；都没有就跳过这个家族——
        # 别把别家专属条目当成通用规格（见函数开头说明）。
        pick = None
        if provider_id:
            pick = next((i for i in items if i.provider == provider_id), None)
        pick = pick or next((i for i in items if i.provider is None), None)
        if pick is None:
            if provider_id is None:
                pick = items[0]
            else:
                continue
        best = pick
    return best


def guess_from_name(upstream_id: str) -> ModelPreset:
    """Heuristic defaults for a model with no preset (name-pattern based).

    刻意保守：上下文一律按 256K 估（不冒充 1M），max_output 不填——
    猜出来的数字配错了比留空更糟。``spec_source="estimated"`` 让表单标「预估」。
    """
    name = _normalize(upstream_id)
    vision = 5.0 if any(t in name for t in ("vision", "vl", "vlm", "image", "pic", "omni")) else 0.0
    coder = 8.5 if "coder" in name or "code" in name else 7.0
    reasoning = 9.0 if any(t in name for t in ("reason", "r1", "think", "o1", "deepseek-r")) else 7.0
    flash = any(t in name for t in ("flash", "lite", "mini", "small", "nano", "fast", "turbo"))
    speed = 9.0 if flash else 6.0
    cost = 9.5 if flash else 7.0
    long_ctx = 8.0 if any(t in name for t in ("long", "128k", "256k", "1m", "1000k")) else 5.0
    return ModelPreset(
        family=name,
        display_name=name,
        # 未收录：保守 256K，不按名字猜 1M
        context_window=256_000,
        capabilities={
            "coding": coder, "reasoning": reasoning, "tool_use": 7.5, "vision": vision,
            "long_context": long_ctx, "structured_output": 7.5, "speed": speed, "cost": cost,
        },
        input_price=0.0, output_price=0.0,
        description="未收录模型（按名字推断，规格未核对）",
        providers=(),
        spec_source="estimated",
    )


def preset_for(upstream_id: str, provider_id: str | None = None) -> ModelPreset:
    """Preset if known, else a name-pattern guess. 供应商专属优先。"""
    return match_preset(upstream_id, provider_id) or guess_from_name(upstream_id)


__all__ = [
    "EFFORT_RANK",
    "ModelPreset",
    "guess_from_name",
    "highest_effort",
    "match_preset",
    "preset_for",
]
