"""Configuration models: providers, credentials, deployments, models, aliases."""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.logging import get_logger

logger = get_logger("models.provider")

#: Capability dimensions every model is scored on (0-10).
CAPABILITY_NAMES: tuple[str, ...] = (
    "coding",
    "reasoning",
    "tool_use",
    "vision",
    "long_context",
    "structured_output",
    "speed",
    "cost",
)


class CapabilityScores(BaseModel):
    """0-10 scores. ``cost`` is inverted: 10 means cheapest."""

    model_config = ConfigDict(extra="forbid")

    coding: float = 5.0
    reasoning: float = 5.0
    tool_use: float = 5.0
    vision: float = 5.0
    long_context: float = 5.0
    structured_output: float = 5.0
    speed: float = 5.0
    cost: float = 5.0

    @model_validator(mode="before")
    @classmethod
    def _drop_unknown(cls, data: Any) -> Any:
        """只认八个合法维度，其余键丢弃并记日志。"""
        if not isinstance(data, dict):
            return data
        dropped = [k for k in data if k not in CAPABILITY_NAMES]
        if dropped:
            logger.warning("capabilities 忽略非法维度 %s", ", ".join(map(str, dropped)))
        return {k: v for k, v in data.items() if k in CAPABILITY_NAMES}

    @field_validator("*")
    @classmethod
    def _clamp(cls, value: float) -> float:
        return float(min(10.0, max(0.0, value)))

    def as_dict(self) -> dict[str, float]:
        return {name: float(getattr(self, name)) for name in CAPABILITY_NAMES}


class ProviderType(str, Enum):
    """Supported upstream protocol families."""

    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    GEMINI = "gemini"
    OPENROUTER = "openrouter"
    OLLAMA = "ollama"
    OPENAI_COMPATIBLE = "openai_compatible"


class CredentialConfig(BaseModel):
    """Static credential definition. The secret itself lives in the env var."""

    model_config = ConfigDict(extra="forbid")

    id: str
    provider_id: str | None = None
    #: ``${ENV_VAR}`` reference; the only recommended way to supply a key.
    env: str | None = None
    #: Explicit env var name (equivalent to ``env: ${NAME}``).
    env_var: str | None = None
    #: Inline value, development only. Never commit a real key.
    value: str | None = None
    enabled: bool = True
    priority: int = 100
    weight: float = 1.0
    tags: list[str] = Field(default_factory=list)
    #: Consecutive failures before the credential is marked UNHEALTHY.
    max_consecutive_failures: int = 3

    def env_reference(self) -> str | None:
        """Return the ``${VAR}`` style reference this credential resolves from."""
        if self.env:
            return self.env if self.env.startswith("${") else "${" + self.env + "}"
        if self.env_var:
            return "${" + self.env_var + "}"
        return None


class ProviderConfig(BaseModel):
    """An upstream provider (one endpoint, many credentials)."""

    model_config = ConfigDict(extra="forbid")

    id: str
    type: ProviderType
    base_url: str
    enabled: bool = True
    timeout: float = 60.0
    connect_timeout: float = 10.0
    #: 流式首包超时（秒），0 = 关闭。只管「开流后多久没吐第一个 chunk」，
    #: 不管整条流的读超时（那是 timeout）。给冷 prefill 长尾的供应商
    #: （AMD 实测静默 50-70s、长尾 150s+）设一个上限：超时换腿，
    #: 末腿超时则把前面的腿重排一轮。设太小会误杀正常冷 prefill，
    #: 取值应明显高于该供应商的正常首包时间。
    first_byte_timeout: float = 0.0
    #: Provider-wide retry ceiling for a single credential.
    max_retries: int = 2
    api_version: str | None = None
    #: Extra static headers (never put a key here; use credentials).
    headers: dict[str, str] = Field(default_factory=dict)
    referer: str | None = None
    app_title: str | None = None
    #: Provider specific switches, e.g. ``{"max_tokens_param": "max_completion_tokens"}``.
    options: dict[str, Any] = Field(default_factory=dict)
    credentials: list[CredentialConfig] = Field(default_factory=list)
    health_check_enabled: bool = True

    @model_validator(mode="after")
    def _stamp_provider_id(self) -> ProviderConfig:
        for credential in self.credentials:
            credential.provider_id = self.id
        return self

    @property
    def requires_credential(self) -> bool:
        """Ollama and local endpoints run without an API key."""
        return self.type is not ProviderType.OLLAMA


class DeploymentConfig(BaseModel):
    """A concrete (provider, upstream model) pair - the unit of failover."""

    model_config = ConfigDict(extra="forbid")

    id: str
    provider_id: str
    #: Provider-native model name sent upstream, e.g. ``gpt-5-mini``.
    model: str
    enabled: bool = True
    priority: int = 100
    weight: float = 1.0
    context_window: int = 128_000
    max_output_tokens: int | None = None
    #: Overrides merged on top of the model's capability scores.
    capabilities: dict[str, float] = Field(default_factory=dict)
    #: Per-deployment hard gates: the deployment is only considered when the
    #: *request's* requirement on these dimensions is at least as strong.
    #:
    #: ``requires`` on a :class:`ModelAliasConfig` says "the request must have
    #: capability X"; this field says the opposite - "this deployment is only
    #: worth calling for requests that already demand quality X". It is the
    #: missing knob that lets one target list hold both a flagship and cheap
    #: models without the linear weighted sum collapsing to a single winner:
    #: instead of fighting over the *score*, each deployment declares which
    #: class of request it is allowed to serve.
    #:
    #: Keys are capability dimension names; values are 0-10 minimums on the
    #: requirement's ``weights`` (i.e. inferred importance, **not** the model's
    #: own score). A request whose reasoning weight is ``5.0`` (reasoning
    #: keywords detected) clears ``reasoning: 3.0``; a plain "hi" (weight 1.0)
    #: does not, and that deployment is gated out for it.
    #:
    #: Empty (default) = consider this deployment for every request, exactly
    #: the behaviour before this field existed.
    request_requires: dict[str, float] = Field(default_factory=dict)
    #: 输入 token 软上限：估算输入超过这个数时，该部署**降权到队尾**（不是
    #: 硬过滤，仍留在故障转移链里兜底）。
    #:
    #: 与 ``request_requires`` 的区别：后者看「请求要什么能力」，这个看
    #: 「请求有多大」。存在的理由（2026-12-03 实测）：商汤的 429 是账号级
    #: tpm/rpm，单请求 5 万 token 的冷请求能过，15 万+ 冷请求必 429；
    #: 而一次 429 会让该账号进入上游惩罚冷却，连累后续小请求。大请求先打
    #: 商汤等于用一个注定失败的往返换账号污染，不如直接给能扛的腿。
    #: ``None``（默认）= 不限制。``0`` 等同于 ``None``（不限制）——与项目
    #: 既有约定一致（额度写 0 是「不限制」的明确意图，见 docs/额度与限流.md），
    #: 所以校验用 ``ge=0`` 而不是 ``gt=0``：写 0 不该让整个配置 reload 失败。
    input_token_limit: int | None = Field(default=None, ge=0)
    #: USD per 1M tokens, informational (used for cost statistics).
    input_cost_per_mtok: float = 0.0
    output_cost_per_mtok: float = 0.0
    #: 价格出处：official / reference / manual。参考价只用于估算量级，
    #: 不得冒充官方结算价。
    price_source: str | None = None
    #: Request parameters this deployment accepts; anything else is reported.
    supported_params: list[str] | None = None
    #: Free-form provider options merged into the outbound payload.
    options: dict[str, Any] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)
    #: 推理等级（reasoning effort）：模型自己支持的思考投入档位，与积分/配额无关。
    #: ``reasoning_efforts`` = 可选档位（官方文档/探测，如 ["none","low","high","max"]；
    #: ``None`` = 未确认；空表 = 明确不支持调档）。``reasoning_effort`` = 运营者选的
    #: 默认下发值；空 = 不指定。``reasoning_effort_default`` = 官方默认档（展示用）。
    #: 客户端请求里显式带了 effort 时以客户端为准。
    reasoning_effort: str | None = None
    reasoning_efforts: list[str] | None = None
    reasoning_effort_default: str | None = None

    @property
    def supports_vision(self) -> bool:
        return self.capabilities.get("vision", 0) > 0


class ModelConfig(BaseModel):
    """A public model exposed by the gateway."""

    model_config = ConfigDict(extra="forbid")

    id: str
    display_name: str | None = None
    enabled: bool = True
    context_window: int = 128_000
    capabilities: CapabilityScores = Field(default_factory=CapabilityScores)
    deployments: list[DeploymentConfig] = Field(default_factory=list)
    description: str | None = None
    owned_by: str | None = None
    #: 部署选择策略：直接调模型名（非别名）时生效。空 = 默认 capability。
    #: 多部署同分时建议设 round_robin，否则字母序靠前的永远优先。
    strategy: str | None = None

    def effective_capabilities(self, deployment: DeploymentConfig) -> CapabilityScores:
        """Model scores with per-deployment overrides applied."""
        base = self.capabilities.as_dict()
        base.update({k: v for k, v in deployment.capabilities.items() if k in CAPABILITY_NAMES})
        return CapabilityScores(**base)


class AliasStrategy(str, Enum):
    """How an alias orders its candidate models."""

    PRIORITY = "priority"
    CAPABILITY = "capability"
    COST = "cost"
    SPEED = "speed"
    ROUND_ROBIN = "round_robin"
    WEIGHTED = "weighted"


class ModelAliasConfig(BaseModel):
    """``zk-coding`` -> an ordered list of concrete models."""

    model_config = ConfigDict(extra="forbid")

    name: str
    targets: list[str] = Field(default_factory=list)
    strategy: AliasStrategy = AliasStrategy.PRIORITY
    description: str | None = None
    enabled: bool = True
    #: Hard capability gates, e.g. ``{"vision": 1}`` means "must support images".
    requires: dict[str, float] = Field(default_factory=dict)
    #: Relative importance when ``strategy=capability``; defaults to weights inferred
    #: from the request.
    weights: dict[str, float] = Field(default_factory=dict)
    fallback_to_local: bool = False
    #: When true, `targets[0]` is a hard pin that always leads the attempt order,
    #: even under `strategy=capability`. Set by the console's model hot-swap so an
    #: explicit operator choice overrides the capability ranking.
    pin_first: bool = False
    #: The **front-line** ("接口") model: an explicitly named model that always
    #: leads the attempt order when it is eligible, regardless of capability
    #: scores. Independent of ``targets`` order on purpose - changing the front
    #: model must not mean reordering a list and accidentally re-prioritising
    #: everything else.
    #:
    #: Why it exists (2026-09-28): ``zk-long``'s first target kept timing out on
    #: NVIDIA (60s per attempt, three attempts in a row), so the client waited
    #: minutes with no bytes at all. The operator's ask was explicit: pick a
    #: model that actually answers, put it in front, keep content-based routing
    #: for everything behind it, and make the front model a one-line change they
    #: can adjust at any time. Set it per alias in ``config/models.yaml`` or
    #: ``POST /admin/aliases`` - no restart needed for the latter.
    #:
    #: Not a latch: if the front model is gated out (e.g. no vision for an image
    #: request), unavailable, or in cooldown, the routed chain behind it takes
    #: over exactly as before.
    front_model: str | None = None

    @field_validator("targets")
    @classmethod
    def _dedupe(cls, value: list[str]) -> list[str]:
        seen: dict[str, None] = {}
        for item in value:
            seen.setdefault(item, None)
        return list(seen)


__all__ = [
    "CAPABILITY_NAMES",
    "AliasStrategy",
    "CapabilityScores",
    "CredentialConfig",
    "DeploymentConfig",
    "ModelAliasConfig",
    "ModelConfig",
    "ProviderConfig",
    "ProviderType",
]
