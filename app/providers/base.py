"""Provider abstraction.

``ProviderAdapter`` is the single seam between the router and the outside world.
Every adapter must:

* hold **no** credentials itself (they come from the pool, per call);
* translate an OpenAI-shaped :class:`ChatCompletionRequest` into the provider's
  native payload and report parameters it could not map;
* translate native responses / errors back into the canonical shapes.

The canonical shapes are the OpenAI ones, which makes ``/v1/chat/completions``
compatibility a property of the adapters rather than of the API layer.
"""

from __future__ import annotations

import abc
import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.core.errors import (
    BadGatewayError,
    ConnectionFailureError,
    UpstreamTimeoutError,
    UpstreamUnknownError,
    ZKAIError,
)
from app.core.logging import get_logger
from app.core.security import redact_mapping
from app.models.credential import CredentialRuntime
from app.models.presets import match_preset
from app.models.provider import DeploymentConfig, ModelConfig, ProviderConfig, ProviderType
from app.models.request import ChatCompletionRequest, ChatMessage
from app.models.response import (
    ChatCompletionChunk,
    ChatCompletionChunkChoice,
    ChatCompletionResponse,
    ChunkDelta,
    Usage,
)
from app.retry.classifier import ErrorClassifier, ErrorInfo

logger = get_logger("provider")


#: 「关思考」的多种客户端写法：False / 0 / "false" / "off" / "disabled"。
_OFF_VALUES = frozenset({"false", "0", "no", "off", "disabled", "none"})


def _switch_is_off(value: Any) -> bool:
    """True only for an explicit off-switch (missing/None is not "off")."""
    if value is False:
        return True
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value == 0:
        return True
    if isinstance(value, str):
        return value.strip().lower() in _OFF_VALUES
    return False


def _normalize_reasoning_effort(
    value: Any, deployment: DeploymentConfig
) -> str | None:
    """Fold a client effort onto the deployment's declared vocabulary.

    ``None`` means "cannot be expressed upstream — drop it": strict upstreams
    answer 400 for an unknown level. 空/未知档位表不约束（原样返回）——现役很多
    部署没填 ``reasoning_efforts``（可能是未探测，不一定是明确不支持），
    一刀切删除会把客户端明确的思考强度吞掉。
    """
    if not isinstance(value, str):
        return None
    level = value.strip().lower()
    if not level:
        return None
    levels = [
        str(item).strip().lower() for item in (deployment.reasoning_efforts or [])
    ]
    if not levels:
        return level
    if level in levels:
        return level
    preset = match_preset(deployment.model, deployment.provider_id)
    aliases = (preset.reasoning_effort_aliases if preset else {}) or {}
    mapped = str(aliases.get(level) or "").strip().lower()
    return mapped if mapped in levels else None


def _wire_message(message: ChatMessage) -> dict[str, Any]:
    """Render one message for the OpenAI-compatible wire format.

    The invariant this exists to protect: **an assistant message that carries
    ``tool_calls`` must still carry ``content``.** ``exclude_none=True`` used to
    drop the key entirely (the canonical model stores ``content=None`` for that
    shape), and OpenAI's own API tolerates that - but strict deserialisers do
    not. NVIDIA NIM rejected it with
    ``missing field `content` at line 1 column 3210887`` and, because a 400 is
    classified as "the caller's fault" (no retry, no credential switch, no
    failover), the whole request died at the *last* deployment in the chain.
    Three real requests hit this on 2026-09-27 (``claude-cli`` user agent).

    Fixed at the wire boundary rather than in the canonical request: ``content
    is None`` carries meaning internally (history trimming and the token
    estimator both branch on it), and an empty string is what the field is
    supposed to mean anyway - the assistant said nothing, it only called tools.
    """
    rendered = message.model_dump(exclude_none=True)
    # OpenAI 新版 API 用 developer 代替 system，但很多上游（DeepSeek /
    # NVIDIA NIM / 魔搭）只认 system。在 wire 边界归一化，内部保留 developer
    # 语义（历史裁剪 / token 估计不需要区分）。
    if rendered.get("role") == "developer":
        rendered["role"] = "system"
    if "content" not in rendered and rendered.get("role") in {"assistant", "tool"}:
        rendered["content"] = ""
    return rendered


def _sse_buffer_complete(lines: list[str]) -> bool:
    """True when the buffered ``data:`` lines already form a complete SSE payload.

    Used to flush a buffered event when the *next* ``data:`` line arrives without
    a blank separator: a buffer that parses as JSON (or is ``[DONE]``) is by
    definition complete, so the new line starts a fresh event.
    """
    text = "\n".join(lines).strip()
    if text == "[DONE]":
        return True
    try:
        json.loads(text)
        return True
    except (json.JSONDecodeError, ValueError):
        return False


@dataclass(slots=True)
class ProviderContext:
    """Everything an adapter needs to know about the current attempt."""

    request_id: str
    deployment: DeploymentConfig
    model: ModelConfig
    credential: CredentialRuntime | None = None
    timeout: float = 60.0
    stream: bool = False
    attempt: int = 1
    #: Cap for *this* attempt, in seconds (0 = no per-attempt cap).
    #:
    #: Distinct from ``timeout`` on purpose. ``timeout`` is the provider's own
    #: configured ceiling; this is the slice of the request's wall-clock budget
    #: the scheduler has allocated to the attempt currently in flight. Without
    #: it a single slow leg can consume the whole budget and the remaining
    #: providers never get tried - measured 2026-10-25: one AMD attempt ran
    #: 701s while the request had a 300s budget, and 48 of 154 failed ds
    #: requests (31%) died that way with two healthy providers untouched.
    attempt_timeout: float = 0.0
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def upstream_model(self) -> str:
        return self.deployment.model

    @property
    def credential_id(self) -> str | None:
        return self.credential.id if self.credential else None

    @property
    def credential_secret(self) -> str | None:
        return self.credential.secret if self.credential else None


@dataclass(slots=True)
class HealthCheckResult:
    """Outcome of a provider/credential probe."""

    provider_id: str
    ok: bool
    credential_id: str | None = None
    latency_ms: float = 0.0
    models: list[str] = field(default_factory=list)
    error_type: str | None = None
    detail: str | None = None
    checked_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "credential_id": self.credential_id,
            "ok": self.ok,
            "latency_ms": round(self.latency_ms, 2),
            "models": self.models[:50],
            "error_type": self.error_type,
            "detail": self.detail,
            "checked_at": self.checked_at,
        }


class UnsupportedParams(Exception):
    """Raised by callers that opt into strict parameter handling."""

    def __init__(self, params: list[str], provider_id: str) -> None:
        super().__init__(
            f"provider '{provider_id}' cannot map parameters: {', '.join(sorted(params))}"
        )
        self.params = params


class ProviderAdapter(abc.ABC):
    """Base class for every provider implementation."""

    provider_type: ProviderType = ProviderType.OPENAI_COMPATIBLE
    #: Parameters the adapter knows how to map. ``None`` means "everything it
    #: receives", subclasses should override with an explicit set.
    supported_params: frozenset[str] = frozenset()
    supports_streaming: bool = True
    #: True when the provider can also reach the OpenAI wire protocol.
    openai_compatible: bool = False

    def __init__(self, config: ProviderConfig) -> None:
        self.config = config
        self.provider_id = config.id
        self.base_url = config.base_url.rstrip("/")
        self.classifier = ErrorClassifier()
        self._client: httpx.AsyncClient | None = None

    # ------------------------------------------------------------------ #
    # Payload helpers
    # ------------------------------------------------------------------ #
    def _clamped_max_tokens(
        self, request: ChatCompletionRequest, deployment: DeploymentConfig
    ) -> int | None:
        """客户端的输出预算，截断到部署上限；``None`` = 客户端没给有效值。

        为什么在基类而不是某个适配器：三个适配器（OpenAI 兼容 / Anthropic /
        Gemini）守的是**同一条不变量**——客户端 max_tokens 不得超过部署的
        ``max_output_tokens``，否则严格上游直接 400（WorkBuddy 实测传
        >131072，商汤报 ``field MaxTokens invalid, should be in [1, 131072]``）。
        2026-11-18 只在 OpenAI 兼容路径修了它，Anthropic/Gemini 同款漏洞仍在；
        收敛到基类后，新增适配器自动继承这条保护，不会再漏一处。

        0/负数视为「没给」：OpenAI 语义里 max_tokens 必须 ≥1，传 0 的客户端
        实际想要的是「用默认值」，回退部署上限由各调用方自己接。
        """
        max_tokens = request.effective_max_tokens
        if max_tokens is None or max_tokens <= 0:
            return None
        cap = deployment.max_output_tokens
        if cap and max_tokens > cap:
            logger.debug(
                "provider=%s model=%s 客户端 max_tokens=%d 超过部署上限 %d，已截断",
                self.provider_id,
                deployment.model,
                max_tokens,
                cap,
            )
            return cap
        return max_tokens

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #
    @property
    def client(self) -> httpx.AsyncClient:
        """Lazily created shared ``httpx.AsyncClient`` (connection pooling)."""
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=self._timeout_config(self.config.timeout),
                limits=httpx.Limits(max_connections=50, max_keepalive_connections=10),
                follow_redirects=True,
                headers={"user-agent": "ZK-AI/0.1 (+personal-ai-gateway)"},
                # ``ProviderConfig.max_retries`` used to be read by nothing at
                # all - the field existed, providers.yaml set NVIDIA to 0 and
                # documented why, and the adapter still built a default client
                # with retries=2. That is how a "documented" fix silently does
                # nothing. It is a *connection*-level retry (a refused/reset
                # socket), which is why NVIDIA's 0 is safe and SenseNova's 2 is
                # not: a hung request is not a dead socket, and re-dialling does
                # not rescue it - the read timeout has to fire and let the
                # scheduler fail over instead.
                # ``trust_env=True`` is explicit because replacing the default
                # transport is exactly how one loses the Windows system proxy.
                transport=httpx.AsyncHTTPTransport(
                    retries=max(0, int(self.config.max_retries)),
                    trust_env=True,
                ),
            )
        return self._client

    async def aclose(self) -> None:
        """Close the underlying HTTP client."""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    @staticmethod
    def _timeout_config(seconds: float) -> httpx.Timeout:
        """Connect timeout is short; read timeout carries the long generation."""
        return httpx.Timeout(seconds, connect=min(10.0, seconds))

    def request_timeout(self, ctx: ProviderContext) -> httpx.Timeout:
        """Per-attempt timeout (streams use a read timeout as an idle guard).

        The provider's configured ``timeout`` wins over the process-wide
        ``request_timeout``: reasoning models (K3, GLM-5.2) legitimately run for
        minutes, and a global default - or a smoke-test override - must not
        silently cap them. The larger of the two is the effective read timeout.

        ``ctx.attempt_timeout`` is the exception, and it only ever *lowers* the
        ceiling: it is the slice of the request's wall-clock budget the scheduler
        allocated to this one attempt (see ``ProviderContext.attempt_timeout``).
        A single slow leg must not be able to eat the budget the remaining
        providers need.
        """
        provider_cap = self.config.timeout
        if ctx.attempt_timeout and ctx.attempt_timeout > 0:
            provider_cap = min(provider_cap, ctx.attempt_timeout)
        if ctx.stream:
            return httpx.Timeout(
                provider_cap,
                connect=min(10.0, self.config.connect_timeout),
                read=provider_cap,
            )
        timeout = max(ctx.timeout or 0.0, provider_cap)
        return httpx.Timeout(timeout, connect=min(10.0, self.config.connect_timeout))

    # ------------------------------------------------------------------ #
    # Interface
    # ------------------------------------------------------------------ #
    @abc.abstractmethod
    async def chat(
        self,
        request: ChatCompletionRequest,
        ctx: ProviderContext,
    ) -> ChatCompletionResponse:
        """Execute a non-streaming completion."""

    @abc.abstractmethod
    def stream(
        self,
        request: ChatCompletionRequest,
        ctx: ProviderContext,
    ) -> AsyncIterator[ChatCompletionChunk]:
        """Execute a streaming completion (async generator)."""

    @abc.abstractmethod
    async def list_models(self, credential: CredentialRuntime | None = None) -> list[str]:
        """List provider-native model identifiers."""

    async def model_catalogue(
        self, credential: CredentialRuntime | None = None
    ) -> dict[str, dict[str, Any]]:
        """Model ids mapped to the raw upstream entry, when the provider offers one.

        The default keeps only the ids (most providers answer with nothing more),
        so callers must not assume an entry exists. Adapters that receive rich
        per-model metadata (context window, vision, reasoning…) override this so
        the console can fill a form from measured data instead of a guess.
        """
        return {model_id: {} for model_id in await self.list_models(credential)}

    @abc.abstractmethod
    def build_payload(
        self, request: ChatCompletionRequest, deployment: DeploymentConfig
    ) -> tuple[dict[str, Any], list[str]]:
        """Return ``(native_payload, unsupported_parameter_names)``."""

    @abc.abstractmethod
    def normalize_response(self, payload: dict[str, Any]) -> ChatCompletionResponse:
        """Convert a native non-streaming payload into the canonical shape."""

    # ------------------------------------------------------------------ #
    # Thinking / answer recovery (protocol-independent)
    # ------------------------------------------------------------------ #
    @staticmethod
    def _recover_reasoning_only_content(response: ChatCompletionResponse) -> None:
        """Substitute the thinking text when a reasoning model produced no answer.

        Reasoning models (SenseNova ``*-flash-lite``, DeepSeek ``*-pro``, Kimi K3,
        GLM-5.2, StepFun ``step-*`` …) emit their chain of thought first and the
        answer second. When the answer is cut off by ``max_tokens``, ``content``
        comes back as an empty string while the thinking sits in ``reasoning`` /
        ``reasoning_content``. Returning that empty string silently is a bad
        failure mode - the caller sees HTTP 200 with nothing in it. Surface the
        reasoning instead and mark the finish reason so the truncation stays visible.
        """
        for choice in response.choices:
            message = choice.message
            if message.content:
                continue
            # A tool-call turn legitimately has no text: the answer *is* the call.
            # Promoting the thinking here would staple commentary onto a tool call.
            # Keep it as ``reasoning`` - Anthropic clients expect a thinking block
            # ahead of ``tool_use``, and the strip switch removes it on demand.
            if message.tool_calls:
                continue
            extra = message.model_extra
            if not extra:
                continue
            reasoning = extra.get("reasoning") or extra.get("reasoning_content")
            if not isinstance(reasoning, str) or not reasoning.strip():
                continue
            message.content = reasoning
            extra["content_recovered_from_reasoning"] = True
            # Text moved into ``content``; drop the source fields so clients
            # that read both do not render the same text twice.
            extra.pop("reasoning_content", None)
            extra.pop("reasoning", None)
            if choice.finish_reason is None:
                choice.finish_reason = "length"

    @staticmethod
    def _recover_reasoning_only_chunks(chunk: ChatCompletionChunk) -> None:
        """Surface ``reasoning_content`` when a provider streams no ``content``.

        ModelScope and SenseNova put the whole answer in ``reasoning_content``
        during streaming and leave ``delta.content`` empty. Without this the
        client receives a stream of empty deltas and renders nothing, even
        though the upstream call succeeded. Mirrors the non-streaming
        :meth:`_recover_reasoning_only_content` behaviour.
        """
        for choice in chunk.choices:
            choice.recover_reasoning_only_delta()

    # ------------------------------------------------------------------ #
    # Optional overrides
    # ------------------------------------------------------------------ #
    #: 健康检查里最多拿几个模型做真实推理探测。0 = 只查目录（旧行为）。
    #: 取 3 是因为目录里可能混着账号无权限的条目（商汤目录就同时列了能用的
    #: `deepseek-flash` 和 403 的 `deepseek-v4.1-flash`），只探一个会误报。
    health_probe_models: int = 3

    async def health_check(self, credential: CredentialRuntime | None = None) -> HealthCheckResult:
        """Cheap probe: list models, then **actually run a tiny inference**.

        2026-09-29 修的坑：原来只调 :meth:`list_models`（即 ``/v1/models``），
        而那只证明「鉴权通过、目录可达」。NVIDIA 的推理**100% 不可用**
        （glm-5.3 挂死、kimi-k3 报 Function not found、81 个模型全废），
        健康检查却一直报绿灯——于是它留在所有故障转移链上，累计烧掉
        **60.9 小时**的纯等待。**和「模型市场只看目录」是同一个错**：
        把「目录里有」当成了「能调用」。

        现在：目录通了之后，再对前 N 个模型各发一次 ``max_tokens=1`` 的真实
        请求；**任意一个成功即判定健康**（目录里可能混着无权限条目），
        全失败则如实报不健康并带上最后一次的错误原因。
        """
        started = time.perf_counter()
        try:
            models = await self.list_models(credential)
        except ZKAIError as exc:
            return HealthCheckResult(
                provider_id=self.provider_id,
                credential_id=credential.id if credential else None,
                ok=False,
                latency_ms=(time.perf_counter() - started) * 1000,
                error_type=exc.error_type,
                detail=exc.message,
            )

        probe_budget = max(0, int(self.health_probe_models))
        if probe_budget and models:
            verdict = await self._probe_inference(models[:probe_budget], credential)
            if verdict is not None:
                return HealthCheckResult(
                    provider_id=self.provider_id,
                    credential_id=credential.id if credential else None,
                    ok=False,
                    latency_ms=(time.perf_counter() - started) * 1000,
                    error_type=verdict.error_type,
                    detail=(
                        f"目录可达（{len(models)} 个模型）但推理全部失败——"
                        f"「目录里有」不等于「能调用」。最后错误：{verdict.message}"
                    ),
                    models=models,
                )

        return HealthCheckResult(
            provider_id=self.provider_id,
            credential_id=credential.id if credential else None,
            ok=True,
            latency_ms=(time.perf_counter() - started) * 1000,
            models=models,
        )

    async def _probe_inference(
        self, candidates: list[str], credential: CredentialRuntime | None
    ) -> ZKAIError | None:
        """对候选模型各发一次最小推理请求。

        全部失败时返回**最后一个** ZKAIError（最有代表性的原因），
        任意一个成功则返回 ``None``。探测本身出意外也不抛出——健康检查不该
        因为探测代码而崩，把异常当作一次失败记录即可。
        """
        last_error: ZKAIError | None = None
        for upstream in candidates:
            deployment = DeploymentConfig(
                id=f"__health__{upstream}", provider_id=self.provider_id, model=upstream
            )
            model = ModelConfig(id=f"__health__{upstream}", display_name=upstream)
            request = ChatCompletionRequest(
                model=model.id,
                messages=[ChatMessage(role="user", content="ping")],
                max_tokens=1,
            )
            ctx = ProviderContext(
                request_id=f"health_{upstream}",
                deployment=deployment,
                model=model,
                credential=credential,
                timeout=min(20.0, self.config.timeout or 20.0),
                stream=False,
            )
            try:
                await self.chat(request, ctx)
                return None
            except ZKAIError as exc:
                last_error = exc
            except Exception as exc:  # 探测失败本身就是结论，不向上抛
                last_error = self.normalize_error(exc)
        return last_error

    def normalize_error(self, exc: BaseException) -> ZKAIError:
        """Translate any exception into the gateway's error hierarchy."""
        info = self.classifier.classify(exc)
        return info.to_error(provider=self.provider_id)

    # ------------------------------------------------------------------ #
    # Helpers shared by HTTP adapters
    # ------------------------------------------------------------------ #
    def _base_headers(self) -> dict[str, str]:
        headers = {"content-type": "application/json", "accept": "application/json"}
        headers.update(self.config.headers)
        return headers

    @abc.abstractmethod
    def _auth_headers(self, credential: CredentialRuntime | None) -> dict[str, str]:
        """Provider specific authentication headers."""

    def headers(self, credential: CredentialRuntime | None) -> dict[str, str]:
        headers = self._base_headers()
        headers.update(self._auth_headers(credential))
        return headers

    def _log_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Redacted payload used in debug logs (never contains keys)."""
        safe = redact_mapping(payload)
        if isinstance(safe, dict) and isinstance(safe.get("messages"), list):
            safe["messages"] = f"<{len(safe['messages'])} messages>"
        return safe if isinstance(safe, dict) else {}

    def _raise_for_status(
        self,
        status: int,
        body: Any,
        headers: dict[str, str] | None = None,
        *,
        deployment: DeploymentConfig | None = None,
    ) -> None:
        """Raise a typed :class:`ZKAIError` for a non-2xx upstream response."""
        if 200 <= status < 300:
            return
        info: ErrorInfo = self.classifier.classify_status(status, body=body, headers=headers)
        error = info.to_error(
            provider=self.provider_id,
            model=deployment.model if deployment else None,
        )
        # Attach the upstream detail for diagnostics; the scheduler classifies the
        # exception itself, so no routing hints are smuggled through the object.
        error.raw = {"upstream_status": status, "error_type": info.error_type}
        raise error

    async def _post_json(
        self,
        url: str,
        payload: dict[str, Any],
        *,
        ctx: ProviderContext,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """POST helper with unified error + timeout handling."""
        try:
            response = await self.client.post(
                url,
                json=payload,
                headers=self.headers(ctx.credential),
                timeout=self.request_timeout(ctx),
                params=params,
            )
        except httpx.TimeoutException as exc:
            raise UpstreamTimeoutError(
                f"供应商 {self.provider_id} 超过 {self.config.timeout} 秒无响应（超时）：{exc}",
                provider=self.provider_id,
                model=ctx.upstream_model,
            ) from exc
        except httpx.TransportError as exc:
            raise ConnectionFailureError(
                f"供应商 {self.provider_id} 连接失败：{exc}",
                provider=self.provider_id,
                model=ctx.upstream_model,
            ) from exc

        if response.status_code >= 400:
            body = self._safe_json(await response.aread())
            self._raise_for_status(
                response.status_code,
                body,
                dict(response.headers),
                deployment=ctx.deployment,
            )
        data = self._safe_json(response.content)
        if data is None:
            raise BadGatewayError(
                f"供应商 {self.provider_id} 返回了非 JSON 内容",
                provider=self.provider_id,
            )
        return data

    def _open_stream(
        self,
        url: str,
        payload: dict[str, Any],
        *,
        ctx: ProviderContext,
        params: dict[str, Any] | None = None,
        method: str = "POST",
    ) -> httpx.Response:
        """Placeholder documenting intent; see :meth:`_stream_lines`."""
        raise NotImplementedError

    async def _stream_lines(
        self,
        url: str,
        payload: dict[str, Any],
        *,
        ctx: ProviderContext,
        params: dict[str, Any] | None = None,
        method: str = "POST",
    ) -> AsyncIterator[tuple[str | None, str]]:
        """Yield ``(event, data)`` pairs from an SSE / NDJSON response.

        The caller must consume this generator to completion or close it; both
        paths release the upstream connection (``async with`` inside).
        """
        request = self.client.build_request(
            method,
            url,
            json=payload,
            headers={**self.headers(ctx.credential), "accept": "text/event-stream"},
            timeout=self.request_timeout(ctx),
            params=params,
        )
        try:
            response = await self.client.send(request, stream=True)
        except httpx.TimeoutException as exc:
            raise UpstreamTimeoutError(
                f"供应商 {self.provider_id} 建立流式连接超时：{exc}",
                provider=self.provider_id,
                model=ctx.upstream_model,
            ) from exc
        except httpx.TransportError as exc:
            raise ConnectionFailureError(
                f"供应商 {self.provider_id} 流式连接失败：{exc}",
                provider=self.provider_id,
                model=ctx.upstream_model,
            ) from exc

        try:
            if response.status_code >= 400:
                body = self._safe_json(await response.aread())
                self._raise_for_status(
                    response.status_code,
                    body,
                    dict(response.headers),
                    deployment=ctx.deployment,
                )
            event: str | None = None
            event_buf: str | None = None
            data_buf: list[str] = []
            # Mid-stream failures are the common failure mode for long
            # generations; keep them classified (typed) instead of leaking raw
            # httpx exceptions past the error classifier.
            try:
                async for line in response.aiter_lines():
                    line = line.rstrip("\r")
                    if not line:
                        event = None
                        if data_buf:
                            # SSE multi-line `data:` fields concatenate with \n.
                            yield event_buf, "\n".join(data_buf)
                            data_buf.clear()
                        continue
                    if line.startswith(":"):
                        continue  # SSE comment / keep-alive
                    if line.startswith("event:"):
                        event = line[6:].strip()
                        continue
                    if line.startswith("data:"):
                        # Two layouts exist in the wild: spec-compliant SSE puts a
                        # blank line between events, but some providers emit
                        # back-to-back `data:` lines with no blank. Buffer until a
                        # blank line *or* until the buffer already holds a complete
                        # event (valid JSON / [DONE]) — then flush before starting
                        # the next one. Multi-line `data:` fields join with \n.
                        if data_buf and _sse_buffer_complete(data_buf):
                            yield event_buf, "\n".join(data_buf)
                            data_buf.clear()
                        data_buf.append(line[5:].strip())
                        event_buf = event
                        continue
                    # NDJSON (Ollama native streaming) has no prefix.
                    yield None, line.strip()
            except httpx.TimeoutException as exc:
                raise UpstreamTimeoutError(
                    f"供应商 {self.provider_id} 流式读取中途超时：{exc}",
                    provider=self.provider_id,
                    model=ctx.upstream_model,
                ) from exc
            except httpx.TransportError as exc:
                raise ConnectionFailureError(
                    f"供应商 {self.provider_id} 流式连接中断：{exc}",
                    provider=self.provider_id,
                    model=ctx.upstream_model,
                ) from exc
            if data_buf:
                # Flush a final event that never got its terminating blank line.
                yield event_buf, "\n".join(data_buf)
        finally:
            await response.aclose()

    @staticmethod
    def _safe_json(raw: bytes | str | None) -> Any:
        """Parse a body defensively - never raise on malformed upstream data."""
        if raw is None:
            return None
        if isinstance(raw, bytes):
            if not raw:
                return None
            raw = raw.decode("utf-8", errors="replace")
        text = raw.strip()
        if not text:
            return None
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text[:2000]

    # ------------------------------------------------------------------ #
    # Streaming helpers
    # ------------------------------------------------------------------ #
    def _chunk(
        self,
        *,
        model: str,
        content: str | None = None,
        role: str | None = None,
        finish_reason: str | None = None,
        tool_calls: list[Any] | None = None,
        usage: Usage | None = None,
        chunk_id: str | None = None,
    ) -> ChatCompletionChunk:
        chunk = ChatCompletionChunk(
            model=model,
            choices=[
                ChatCompletionChunkChoice(
                    index=0,
                    delta=ChunkDelta(role=role, content=content, tool_calls=tool_calls),
                    finish_reason=finish_reason,
                )
            ],
            usage=usage,
        )
        if chunk_id:
            chunk.id = chunk_id
        return chunk

    @staticmethod
    def _parse_arguments(raw: Any) -> str:
        """Tool call arguments must always be a JSON string on the wire."""
        if raw is None:
            return "{}"
        if isinstance(raw, str):
            return raw
        try:
            return json.dumps(raw, ensure_ascii=False)
        except (TypeError, ValueError):  # pragma: no cover - defensive
            return "{}"

    @staticmethod
    def _normalize_finish_reason(reason: str | None) -> str | None:
        """Map provider finish reasons onto the OpenAI vocabulary."""
        if reason is None:
            return None
        mapping = {
            "end_turn": "stop",
            "stop_sequence": "stop",
            "max_tokens": "length",
            "max_output_tokens": "length",
            "tool_use": "tool_calls",
            "function_call": "tool_calls",
            "content_filter": "content_filter",
            "safety": "content_filter",
            "recitation": "content_filter",
            "length": "length",
            "stop": "stop",
            "tool_calls": "tool_calls",
        }
        return mapping.get(reason, reason)


class OpenAICompatibleAdapter(ProviderAdapter):
    """Shared implementation for the OpenAI ``/chat/completions`` wire format.

    Used directly by the OpenAI provider and subclassed by OpenRouter (which adds
    attribution headers) and by ``openai_compatible`` custom endpoints.
    """

    provider_type = ProviderType.OPENAI
    openai_compatible = True
    supported_params = frozenset(
        {
            "model",
            "messages",
            "temperature",
            "top_p",
            "max_tokens",
            "max_completion_tokens",
            "stream",
            "stream_options",
            "tools",
            "tool_choice",
            "response_format",
            "stop",
            "seed",
            "presence_penalty",
            "frequency_penalty",
            "n",
            "user",
            "parallel_tool_calls",
        }
    )

    def _auth_headers(self, credential: CredentialRuntime | None) -> dict[str, str]:
        if credential and credential.secret:
            return {"authorization": f"Bearer {credential.secret}"}
        if self.config.requires_credential:
            return {}
        return {}

    @property
    def chat_completions_url(self) -> str:
        return f"{self.base_url}/chat/completions"

    @property
    def models_url(self) -> str:
        return f"{self.base_url}/models"

    # ------------------------------------------------------------------ #
    def build_payload(
        self, request: ChatCompletionRequest, deployment: DeploymentConfig
    ) -> tuple[dict[str, Any], list[str]]:
        payload: dict[str, Any] = {
            "model": deployment.model,
            "messages": [
                _wire_message(message) for message in request.messages
            ],
        }
        unsupported: list[str] = []

        optional = {
            "temperature": request.temperature,
            "top_p": request.top_p,
            "stop": request.stop,
            "seed": request.seed,
            "presence_penalty": request.presence_penalty,
            "frequency_penalty": request.frequency_penalty,
            "n": request.n,
            "user": request.user,
            "tools": request.tools,
            "tool_choice": request.tool_choice,
            "response_format": request.response_format,
            "parallel_tool_calls": request.parallel_tool_calls,
        }
        for key, value in optional.items():
            if value is None:
                continue
            payload[key] = value
            if key not in self.allowed_params(deployment):
                unsupported.append(key)

        # 截断到部署上限的保护在基类 _clamped_max_tokens（三个适配器共用）。
        max_tokens = self._clamped_max_tokens(request, deployment)
        token_param = self.token_param_name(deployment)
        if max_tokens is not None:
            payload[token_param] = max_tokens
            if token_param not in self.allowed_params(deployment):
                unsupported.append(token_param)
        elif deployment.max_output_tokens:
            payload[token_param] = deployment.max_output_tokens

        if request.stream:
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}

        if request.tool_choice is not None and not request.tools:
            # ``tool_choice`` without tools is rejected by several providers —
            # drop it rather than let the request fail upstream.
            payload.pop("tool_choice", None)

        payload.update(deployment.options)

        extra = request.extra_params()
        # 推理等级只能有一种写法（2026-11-09 实测）：ZCode 3.17.2 会同时发
        # ``reasoning_effort: "max"`` 和 Responses 风格的
        # ``reasoning: {"effort": "max"}``；网关若原样透传，AMD 等严格上游
        # 直接 400「Cannot specify both reasoning_effort and reasoning.effort」。
        # Chat Completions 上游也不认 ``reasoning`` 对象，这里统一收敛成扁平
        # 字段：显式扁平值优先，否则把对象里的 effort 翻过来；其余成员
        # （如 summary）对 chat wire 无意义，丢弃。
        if "reasoning" in extra:
            reasoning = extra.pop("reasoning")
            effort = reasoning.get("effort") if isinstance(reasoning, dict) else None
            if effort and "reasoning_effort" not in extra:
                extra["reasoning_effort"] = effort
        # 思考开关的另外两种写法（2026-11-09 第二轮实测）：ZCode 3.17.2 还会
        # 同时发 ``thinking: {"type": "enabled"}``（Anthropic 风格）和
        # ``enable_thinking: true``（国内上游风格）。两者都不属于 OpenAI
        # chat wire；AMD 直接 400「"thinking" is not supported ... Use
        # "reasoning_effort"」。这里把语义映射到唯一的扁平字段：
        #   type=disabled / enable_thinking=false -> reasoning_effort="none"
        #   enabled/true -> 不指定，让上游用默认档
        # 客户端显式给了 reasoning_effort 时以它为准，两个开关只丢弃。
        thinking = extra.pop("thinking", None)
        enable_thinking = extra.pop("enable_thinking", None)
        if "reasoning_effort" not in extra:
            thinking_disabled = (
                isinstance(thinking, dict)
                and str(thinking.get("type") or "").strip().lower() == "disabled"
            ) or _switch_is_off(thinking) or _switch_is_off(enable_thinking)
            if thinking_disabled:
                extra["reasoning_effort"] = "none"
        # 客户端档位落到部署词表：minimal / xhigh / ultra 这类别名按官方预设
        # 收敛（预设里早就写了表，但之前零消费）；实在表达不了的档位宁可不发，
        # 让严格上游 400 变成「用部署默认档」。
        if "reasoning_effort" in extra:
            normalized_effort = _normalize_reasoning_effort(
                extra["reasoning_effort"], deployment
            )
            if normalized_effort is None:
                logger.debug(
                    "provider=%s model=%s 客户端档位 %r 不在部署词表，已省略",
                    self.provider_id,
                    deployment.model,
                    extra.get("reasoning_effort"),
                )
                extra.pop("reasoning_effort", None)
            else:
                extra["reasoning_effort"] = normalized_effort
        if extra:
            unsupported.extend(extra.keys())
            for key, value in extra.items():
                payload.setdefault(key, value)

        # 推理等级默认档（reasoning_effort）：只在客户端没显式指定时注入。
        # 客户端优先——Codex 的 reasoning.effort / 裸参数 reasoning_effort 都走
        # extra_params 进来，这里绝不能盖掉。空值 = 不指定，让上游用默认。
        if "reasoning_effort" not in payload and deployment.reasoning_effort:
            payload["reasoning_effort"] = deployment.reasoning_effort
        return payload, sorted(set(unsupported))

    def allowed_params(self, deployment: DeploymentConfig) -> set[str]:
        """Which parameters this deployment accepts."""
        if deployment.supported_params is not None:
            return set(deployment.supported_params)
        return set(self.supported_params)

    def token_param_name(self, deployment: DeploymentConfig) -> str:
        """``max_tokens`` unless the deployment opts into the newer naming."""
        return str(deployment.options.get("max_tokens_param", "max_tokens"))

    # ------------------------------------------------------------------ #
    async def chat(
        self, request: ChatCompletionRequest, ctx: ProviderContext
    ) -> ChatCompletionResponse:
        payload, unsupported = self.build_payload(request, ctx.deployment)
        if unsupported:
            logger.info(
                "provider=%s model=%s unmapped params: %s",
                self.provider_id,
                ctx.upstream_model,
                ",".join(unsupported),
            )
        data = await self._post_json(self.chat_completions_url, payload, ctx=ctx)
        response = self.normalize_response(data)
        response.model = ctx.upstream_model
        response.system_fingerprint = response.system_fingerprint or f"zkai-{self.provider_id}"
        return response

    async def stream(
        self, request: ChatCompletionRequest, ctx: ProviderContext
    ) -> AsyncIterator[ChatCompletionChunk]:
        payload, unsupported = self.build_payload(request, ctx.deployment)
        if unsupported:
            logger.info(
                "provider=%s model=%s unmapped params (stream): %s",
                self.provider_id,
                ctx.upstream_model,
                ",".join(unsupported),
            )
        payload["stream"] = True
        payload.setdefault("stream_options", {"include_usage": True})

        async for _event, data in self._stream_lines(self.chat_completions_url, payload, ctx=ctx):
            if data == "[DONE]":
                break
            parsed = self._safe_json(data)
            if not isinstance(parsed, dict):
                continue
            if parsed.get("error"):
                # A mid-stream ``{"error": ...}`` carries no HTTP status; map the
                # body's own error type so a 429-looking failure still cools the
                # credential instead of being treated as a bad-gateway blip.
                body_error = parsed.get("error")
                hint = ""
                if isinstance(body_error, dict):
                    hint = str(body_error.get("type") or body_error.get("code") or "").lower()
                status = 429 if "rate_limit" in hint or "too_many" in hint else 502
                info = self.classifier.classify_status(
                    status, body=parsed, message=self.classifier._extract_message(parsed)
                )
                raise info.to_error(provider=self.provider_id, model=ctx.upstream_model)
            chunk = ChatCompletionChunk.model_validate(parsed)
            self._recover_reasoning_only_chunks(chunk)
            yield chunk

    async def list_models(self, credential: CredentialRuntime | None = None) -> list[str]:
        ctx = ProviderContext(
            request_id="model-list",
            deployment=DeploymentConfig(id="_probe", provider_id=self.provider_id, model=""),
            model=ModelConfig(id="_probe"),
            credential=credential,
            timeout=min(20.0, self.config.timeout),
        )
        try:
            response = await self.client.get(
                self.models_url,
                headers=self.headers(credential),
                timeout=self.request_timeout(ctx),
            )
        except httpx.TimeoutException as exc:
            raise UpstreamTimeoutError(f"HTTP {self.provider_id} timeout", provider=self.provider_id) from exc
        except httpx.TransportError as exc:
            raise ConnectionFailureError(
                f"HTTP {self.provider_id} unreachable", provider=self.provider_id
            ) from exc
        if response.status_code >= 400:
            self._raise_for_status(
                response.status_code, self._safe_json(response.content), dict(response.headers)
            )
        data = self._safe_json(response.content) or {}
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return []
        return [str(item.get("id")) for item in items if isinstance(item, dict) and item.get("id")]

    async def model_catalogue(
        self, credential: CredentialRuntime | None = None
    ) -> dict[str, dict[str, Any]]:
        """Same request as :meth:`list_models`, but keeps each entry's extra fields.

        Providers that add per-model metadata beyond ``id`` (context window, vision
        support, supported parameters) therefore cost no second round-trip: the
        console reads it straight off the response. Anything not announced simply
        maps to ``{}``, which callers treat as "unknown, fall back to presets".
        """
        ctx = ProviderContext(
            request_id="model-catalogue",
            deployment=DeploymentConfig(id="_probe", provider_id=self.provider_id, model=""),
            model=ModelConfig(id="_probe"),
            credential=credential,
            timeout=min(20.0, self.config.timeout),
        )
        try:
            response = await self.client.get(
                self.models_url,
                headers=self.headers(credential),
                timeout=self.request_timeout(ctx),
            )
        except httpx.TimeoutException as exc:
            raise UpstreamTimeoutError(f"HTTP {self.provider_id} timeout", provider=self.provider_id) from exc
        except httpx.TransportError as exc:
            raise ConnectionFailureError(
                f"HTTP {self.provider_id} unreachable", provider=self.provider_id
            ) from exc
        if response.status_code >= 400:
            self._raise_for_status(
                response.status_code, self._safe_json(response.content), dict(response.headers)
            )
        data = self._safe_json(response.content) or {}
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return {}
        catalogue: dict[str, dict[str, Any]] = {}
        for item in items:
            if isinstance(item, dict) and item.get("id"):
                catalogue[str(item["id"])] = item
        return catalogue

    # ------------------------------------------------------------------ #
    def normalize_response(self, payload: dict[str, Any]) -> ChatCompletionResponse:
        """OpenAI payloads already match the canonical shape - validate + pass through."""
        try:
            response = ChatCompletionResponse.model_validate(payload)
        except Exception as exc:  # pragma: no cover - malformed upstream
            raise UpstreamUnknownError(
                f"cannot parse response from provider '{self.provider_id}': {exc}",
                provider=self.provider_id,
            ) from exc
        self._recover_reasoning_only_content(response)
        return response
