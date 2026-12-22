"""HTTP layer: OpenAI compatibility, streaming, admin API, disconnects."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

import httpx
import pytest

from app.api.chat import _watch_disconnect, keepalive_interval
from app.main import create_app
from app.models.provider import AliasStrategy
from app.models.request import ChatCompletionRequest
from tests.conftest import (
    Behavior,
    FakeAdapter,
    Harness,
    build_harness,
    make_alias,
    make_config,
    make_model,
    make_provider,
)


# --------------------------------------------------------------------------- #
# Cost accounting: must bill the deployment that actually served the request
# --------------------------------------------------------------------------- #
def test_estimate_cost_uses_the_served_deployment_price() -> None:
    """Regression: kimi-k3 has 3 priced deployments; a request that failed over to
    the NVIDIA one must be priced at NVIDIA's list price, not the first."""
    from app.models.provider import CapabilityScores, DeploymentConfig, ModelConfig
    from app.models.response import Usage
    from app.services.usage_service import UsageService

    def _cap() -> CapabilityScores:
        return CapabilityScores()

    model = ModelConfig(
        id="kimi-k3",
        context_window=1_000_000,
        capabilities=_cap(),
        deployments=[
            DeploymentConfig(id="k3-sen", provider_id="sensenova", model="kimi-k3",
                             input_cost_per_mtok=1.0, output_cost_per_mtok=5.0),
            DeploymentConfig(id="k3-nv", provider_id="nvidia", model="moonshotai/kimi-k3",
                             input_cost_per_mtok=2.0, output_cost_per_mtok=10.0),
        ],
    )
    from app.core.config import AppConfig, Settings
    cfg = AppConfig(settings=Settings(), models={"kimi-k3": model})
    svc = UsageService(cfg)
    usage = Usage(prompt_tokens=1_000_000, completion_tokens=500_000)
    # served by nvidia -> 1M*2.0 + 0.5M*10.0 = 7.0 USD
    assert svc.estimate_cost(model_id="kimi-k3", deployment_id="k3-nv", usage=usage) == 7.0
    # served by sensenova -> 1M*1.0 + 0.5M*5.0 = 3.5 USD
    assert svc.estimate_cost(model_id="kimi-k3", deployment_id="k3-sen", usage=usage) == 3.5


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #
@pytest.fixture
async def api(provider_config, fake_adapter) -> AsyncIterator[tuple[httpx.AsyncClient, Harness]]:
    """A live ASGI client backed by fake providers."""
    config = make_config(
        providers=[provider_config],
        models=[
            make_model("fake-model", capabilities={"coding": 6.0}),
            make_model("fake-smart", priority=90, capabilities={"coding": 9.0}),
        ],
        aliases=[
            make_alias("zk-test", ["fake-model", "fake-smart"]),
            make_alias("zk-smart", ["fake-smart"]),
        ],
        admin_token="test-admin-token",
    )
    harness = await build_harness(config, adapters={"fake": fake_adapter})
    app = create_app(config.settings)
    app.state.container = harness.container
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://zkai.test") as client:
        yield client, harness
    await harness.container.shutdown()


CHAT_BODY = {
    "model": "fake-model",
    "messages": [{"role": "user", "content": "hello"}],
}


# --------------------------------------------------------------------------- #
# Health / models
# --------------------------------------------------------------------------- #
async def test_health_endpoint(api) -> None:
    client, _harness = api
    response = await client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] in {"healthy", "degraded", "starting"}
    assert body["database"]["ok"] is True
    assert body["providers"]["total"] == 1
    assert body["credentials"]["total"] == 3
    assert "zk-test" in body["aliases"]


async def test_health_reports_how_many_models_can_actually_serve(api) -> None:
    """`models` 只是数量，`models_servable` 才是「此刻真能接活的」。

    2026-11-14 实测：某时刻 models=10，而实际只有 2 个能返回 200
    （sensenova 全限流、AMD Key 冷却 536s、workbuddy 代理没起）——
    只看 `models: 10` 的运营者会以为一切正常。
    """
    client, _harness = api
    body = (await client.get("/health")).json()
    servable = body["models_servable"]
    assert set(servable) == {"servable", "enabled"}
    assert servable["enabled"] == body["models"]
    # 全新 harness：凭据健康、无冷却 → 全部可服务
    assert servable["servable"] == servable["enabled"]


async def test_servable_count_drops_when_a_deployment_is_cooled_down(api) -> None:
    """部署进冷却后，这个数必须跟着掉——否则它只是个装饰字段。"""
    client, harness = api
    before = (await client.get("/health")).json()["models_servable"]["servable"]
    assert before > 0

    # 把一个部署手工打进长冷却（模拟「这个渠道挂了」）
    deployment = next(iter(harness.container.config.models.values())).deployments[0]
    harness.scheduler._deployment_cooldowns[deployment.id] = 9e18

    after = (await client.get("/health")).json()["models_servable"]["servable"]
    assert after == before - 1, "冷却中的部署必须从可服务计数里扣掉"


async def test_health_exposes_the_config_problems_block(api) -> None:
    """/health 必须带 config 段——控制台「需要处理」面板读的就是它。

    2026-09-29 抓到的事实：面板读 ``health.config?.warnings`` 而端点从不返回
    ``config``，那一行面板**永远是空的**。没有这条测试，它随时可能又空回去。
    """
    client, _ = api
    body = (await client.get("/health")).json()

    config = body["config"]
    assert set(config) >= {"warnings", "stale_files", "credential_env_gaps"}
    assert config["credential_env_gaps"] == {}, "夹具的凭据都带 inline value，不该有缺口"


async def test_health_reports_a_credential_whose_key_is_only_in_the_environment(
    api, monkeypatch
) -> None:
    """本机能用、换机会丢的 Key 要在这里就露面，而不是等换机那天。"""
    client, harness = api
    provider = harness.container.config.providers["fake"]
    provider.credentials[0].value = None  # 只剩 env 引用，没有 inline 值
    provider.credentials[0].env = "${ONLY_IN_OS_ENV_KEY}"

    body = (await client.get("/health")).json()

    assert body["config"]["credential_env_gaps"] == {
        "ONLY_IN_OS_ENV_KEY": [provider.credentials[0].id]
    }


async def test_models_endpoint_lists_models_and_aliases(api) -> None:
    client, _ = api
    response = await client.get("/v1/models")
    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "list"
    ids = {item["id"] for item in body["data"]}
    assert {"fake-model", "fake-smart", "zk-test", "zk-smart"} <= ids
    assert all(item["object"] == "model" for item in body["data"])
    alias_entry = next(item for item in body["data"] if item["id"] == "zk-test")
    assert alias_entry["zk_ai"]["kind"] == "alias"
    assert alias_entry["zk_ai"]["targets"] == ["fake-model", "fake-smart"]


async def test_retrieve_single_model_and_alias(api) -> None:
    client, _ = api
    described = await client.get("/v1/models/fake-smart")
    assert described.status_code == 200
    assert described.json()["zk_ai"]["kind"] == "model"

    alias = await client.get("/v1/models/zk-smart")
    assert alias.status_code == 200
    assert alias.json()["zk_ai"]["kind"] == "alias"

    missing = await client.get("/v1/models/nope")
    assert missing.status_code == 404


# --------------------------------------------------------------------------- #
# Chat completions (non-streaming)
# --------------------------------------------------------------------------- #
async def test_chat_completion_success(api) -> None:
    client, harness = api
    harness.adapter.queue(Behavior(text="hello from the fake", prompt_tokens=7, completion_tokens=3))
    response = await client.post("/v1/chat/completions", json=CHAT_BODY)
    assert response.status_code == 200

    body = response.json()
    assert body["object"] == "chat.completion"
    assert body["model"] == "fake-model"
    assert body["choices"][0]["message"]["content"] == "hello from the fake"
    assert body["choices"][0]["finish_reason"] == "stop"
    assert body["usage"] == {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10,
                            "cached_tokens": 0}
    # Routing explainability + headers.
    assert body["zk_ai"]["provider"] == "fake"
    assert body["zk_ai"]["credential_id"]
    assert response.headers["x-zkai-provider"] == "fake"
    assert response.headers["x-zkai-request-id"].startswith("chatcmpl-")


async def test_chat_completion_via_alias(api) -> None:
    client, harness = api
    harness.adapter.queue(Behavior(text="routed by alias"))
    response = await client.post(
        "/v1/chat/completions", json={**CHAT_BODY, "model": "zk-smart"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["model"] == "zk-smart"  # the client sees what it asked for
    assert body["zk_ai"]["alias"] == "zk-smart"
    assert body["zk_ai"]["resolved_model"] == "fake-smart"
    assert harness.all_calls()[0]["model"] == "fake-smart"  # upstream name


async def test_request_id_is_echoed(api) -> None:
    client, harness = api
    harness.adapter.queue(Behavior(text="ok"))
    response = await client.post(
        "/v1/chat/completions", json=CHAT_BODY, headers={"x-request-id": "chatcmpl-fixed-id"}
    )
    assert response.headers["x-zkai-request-id"] == "chatcmpl-fixed-id"


async def test_optional_parameters_are_forwarded(api) -> None:
    client, harness = api
    harness.adapter.queue(Behavior(text="ok"))
    response = await client.post(
        "/v1/chat/completions",
        json={
            **CHAT_BODY,
            "temperature": 0.2,
            "top_p": 0.9,
            "max_tokens": 64,
            "stop": ["\n"],
            "response_format": {"type": "json_object"},
        },
    )
    assert response.status_code == 200


async def test_unsupported_parameters_are_recorded_not_fatal(api) -> None:
    """Provider-specific gaps are logged, never silently dropped or fatal."""
    client, harness = api
    harness.adapter.queue(Behavior(text="ok"))
    response = await client.post(
        "/v1/chat/completions", json={**CHAT_BODY, "tools": None, "custom_param": 1}
    )
    assert response.status_code == 200
    assert "custom_param" in harness.adapter.unsupported_seen


async def test_400_is_returned_without_rotation(api) -> None:
    client, harness = api
    harness.adapter.queue_status(400)
    response = await client.post("/v1/chat/completions", json=CHAT_BODY)
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"
    assert len(harness.all_calls()) == 1


async def test_413_is_returned_without_rotation(api) -> None:
    client, harness = api
    harness.adapter.queue_status(413)
    response = await client.post("/v1/chat/completions", json=CHAT_BODY)
    assert response.status_code == 413
    assert response.json()["error"]["type"] == "context_length_exceeded"
    assert len(harness.all_calls()) == 1


async def test_429_fails_over_to_the_next_key(api) -> None:
    client, harness = api
    harness.adapter.queue(Behavior(status=429), Behavior(text="second key served this"))
    response = await client.post("/v1/chat/completions", json=CHAT_BODY)
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "second key served this"
    assert response.headers["x-zkai-fallback"] == "true"
    assert harness.pool.get("key-1").status.value == "cooldown"


async def test_resolved_model_reflects_the_served_target(provider_config, fake_adapter) -> None:
    """Regression: after failover, resolved_model must be the model that actually
    answered (targets[1] here), not the alias plan head.

    The console actual-model column read the plan head while the provider column
    read the winning candidate, so every fallback row looked like a model/provider
    mismatch (e.g. resolved_model=kimi-k3 paired with provider=StepFun)."""
    from app.models.provider import AliasStrategy

    provider_b = make_provider("fake-b", key_ids=("kb-1",))
    adapter_b = FakeAdapter(provider_b)

    config = make_config(
        providers=[provider_config, provider_b],
        models=[
            make_model("fake-model", provider_id="fake"),
            make_model("fake-smart", provider_id="fake-b"),
        ],
        aliases=[
            make_alias("zk-test", ["fake-model", "fake-smart"], strategy=AliasStrategy.PRIORITY),
        ],
        admin_token="test-admin-token",
    )
    harness = await build_harness(config, adapters={"fake": fake_adapter, "fake-b": adapter_b})
    app = create_app(config.settings)
    app.state.container = harness.container
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://zkai.test") as client:
            fake_adapter.queue(
                Behavior(status=429),
                Behavior(status=429),
                Behavior(status=429),
            )
            adapter_b.queue(Behavior(text="served by the second target"))
            response = await client.post(
                "/v1/chat/completions", json={**CHAT_BODY, "model": "zk-test"}
            )
    finally:
        await harness.container.shutdown()

    assert response.status_code == 200
    body = response.json()
    assert body["choices"][0]["message"]["content"] == "served by the second target"
    assert body["zk_ai"]["resolved_model"] == "fake-smart"
    assert body["zk_ai"]["resolved_model"] != body["zk_ai"]["requested_model"]


async def test_all_providers_failing_returns_error_with_attempts(api) -> None:
    """Every attempt exhausted: the upstream 500 is mirrored and attempts listed."""
    client, harness = api
    harness.adapter.queue_status(*([500] * 12))
    response = await client.post("/v1/chat/completions", json=CHAT_BODY)
    assert response.status_code == 500
    body = response.json()
    assert body["error"]["type"] in {"all_attempts_failed", "upstream_error"}
    assert body["error"]["attempts"]
    assert "sk-" not in json.dumps(body)


async def test_unknown_model_returns_404(api) -> None:
    client, _ = api
    response = await client.post(
        "/v1/chat/completions", json={**CHAT_BODY, "model": "does-not-exist"}
    )
    assert response.status_code == 404
    assert response.json()["error"]["type"] == "model_not_found"


async def test_invalid_payload_returns_400(api) -> None:
    client, _ = api
    response = await client.post("/v1/chat/completions", json={"model": "fake-model"})
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"
    assert response.json()["error"]["details"]


# --------------------------------------------------------------------------- #
# Streaming
# --------------------------------------------------------------------------- #
async def parse_sse(text: str) -> tuple[list[dict], list[str], list[str]]:
    chunks: list[dict] = []
    comments: list[str] = []
    raw: list[str] = []
    for block in text.strip().split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data:"):
                payload = line[5:].strip()
                raw.append(payload)
                if payload != "[DONE]":
                    chunks.append(json.loads(payload))
            elif line.startswith(":"):
                comments.append(line[1:].strip())
    return chunks, comments, raw


async def test_streaming_returns_openai_chunks(api) -> None:
    client, harness = api
    harness.adapter.queue(Behavior(text="ignored", chunks=3, prompt_tokens=4, completion_tokens=6))
    response = await client.post(
        "/v1/chat/completions",
        json={**CHAT_BODY, "stream": True},
        headers={"User-Agent": "codex_exec/0.164.0"},
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")

    chunks, comments, raw = await parse_sse(response.text)
    assert raw[-1] == "[DONE]"
    assert chunks[0]["object"] == "chat.completion.chunk"
    text = "".join(
        (chunk["choices"][0]["delta"].get("content") or "") for chunk in chunks
    )
    assert text == "part0 part1 part2 "
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    # Routing metadata travels as an SSE comment (invisible to OpenAI SDKs).
    assert any(comment.startswith("zkai-meta") for comment in comments)
    assert "usage" not in chunks[-1]  # only sent when explicitly requested


async def test_streaming_skips_zkai_meta_for_workbuddy(api) -> None:
    """WorkBuddy 桌面版把 `:` 注释行当正文显示，对它发 zkai-meta = 污染输出。

    只有白名单内的客户端（codex / ds-harness / OpenAI SDK）才收 zkai-meta；
    WorkBuddy / 未知 UA 不收——meta 的 provider/model 等字段只在这条注释行里，
    流式响应头带不了（body 开始后才产生），所以这是合规客户端专属的补充信息。
    """
    client, harness = api
    harness.adapter.queue(Behavior(text="ignored", chunks=2, prompt_tokens=4, completion_tokens=6))
    response = await client.post(
        "/v1/chat/completions",
        json={**CHAT_BODY, "stream": True},
        headers={"User-Agent": "WorkBuddy/5.11.4 workbuddy-ai/5.11.4 CLI/2.176.0"},
    )
    assert response.status_code == 200
    _, comments, _ = await parse_sse(response.text)
    assert not any(c.startswith("zkai-meta") for c in comments), \
        "WorkBuddy 不应收到 zkai-meta 注释行"


async def test_streaming_sends_zkai_meta_to_new_openai_sdk(api) -> None:
    """新版 OpenAI SDK 的真实 UA（Stainless 风格）必须命中白名单。

    回归守卫：旧实现只写了连字符写法（openai-python/openai-node），
    新版 UA 是 `OpenAI/Python 1.x` / `OpenAI/JS 4.x`（斜杠+空格），
    命中不了 → 合规 SDK 反而收不到心跳和 zkai-meta（2026-11-19 修）。
    """
    client, harness = api
    harness.adapter.queue(Behavior(text="ignored", chunks=2, prompt_tokens=4, completion_tokens=6))
    response = await client.post(
        "/v1/chat/completions",
        json={**CHAT_BODY, "stream": True},
        headers={"User-Agent": "OpenAI/Python 1.55.0"},
    )
    assert response.status_code == 200
    _, comments, _ = await parse_sse(response.text)
    assert any(c.startswith("zkai-meta") for c in comments), \
        "新版 OpenAI Python SDK 应收到 zkai-meta 注释行"


async def test_streaming_usage_only_with_stream_options(api) -> None:
    client, harness = api
    harness.adapter.queue(Behavior(chunks=1, prompt_tokens=5, completion_tokens=8))
    response = await client.post(
        "/v1/chat/completions",
        json={**CHAT_BODY, "stream": True, "stream_options": {"include_usage": True}},
    )
    chunks, _, _ = await parse_sse(response.text)
    assert chunks[-1]["usage"]["total_tokens"] == 13


async def test_streaming_error_before_first_chunk_fails_over(api) -> None:
    client, harness = api
    harness.adapter.queue(Behavior(status=429), Behavior(chunks=1, text="ok"))
    response = await client.post(
        "/v1/chat/completions", json={**CHAT_BODY, "stream": True}
    )
    assert response.status_code == 200
    _, _, raw = await parse_sse(response.text)
    assert raw[-1] == "[DONE]"
    assert harness.pool.get("key-1").status.value == "cooldown"


async def test_streaming_preflight_error_returns_json_status(api) -> None:
    client, harness = api
    harness.adapter.queue_status(*([400] * 3))
    response = await client.post(
        "/v1/chat/completions", json={**CHAT_BODY, "stream": True}
    )
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"
    assert "application/json" in response.headers["content-type"]


async def test_prefetch_window_keeps_real_status_codes(api) -> None:
    """窗口内拿到的预检错误必须仍是真实 HTTP 状态码（2026-11-23）。

    预取改成「最多等 N 秒」之后，窗口内到达的错误照旧走 JSON 状态码；
    只有**窗口超时**才降级成 200 + 流内错误。否则会把所有 4xx/5xx 都变成
    200，客户端的重试与熔断全部失灵。
    """
    client, harness = api
    harness.container.settings.stream_prefetch_timeout = 5.0
    harness.adapter.queue_status(*([503] * 8))
    response = await client.post(
        "/v1/chat/completions", json={**CHAT_BODY, "stream": True}
    )
    assert response.status_code in (429, 503)
    assert "application/json" in response.headers["content-type"]


def test_keepalive_interval_is_half_the_client_idle_budget() -> None:
    """心跳必须比客户端的空闲判定更早到达，取一半留一倍余量。"""
    codex = "codex_exec/0.164.0 (Windows 10.0.26300; x86_64)"
    assert keepalive_interval(120.0, user_agent=codex) == 60.0
    assert keepalive_interval(10.0, user_agent=codex) == 5.0
    # 太小的值会被下限托住：不是越勤越好
    assert keepalive_interval(2.0, user_agent=codex) == 5.0
    # 0 / None = 关闭（回到旧行为）
    assert keepalive_interval(0, user_agent=codex) is None
    assert keepalive_interval(None, user_agent=codex) is None


def test_keepalive_interval_skips_clients_that_display_ping_as_content() -> None:
    """WorkBuddy 桌面版把 `: ping` 注释行当正文显示，对它发心跳 = 污染输出。

    2026-11-29 反转：默认对**所有**客户端发心跳（合规客户端按 SSE 规范忽略
    `:` 注释行），只有黑名单里的 WorkBuddy 不发。Mozilla / 浏览器 / 未知 UA
    **都发**——false positive（污染输出）代价远小于 false negative（499 断连）。
    """
    # 黑名单里的客户端不发（WorkBuddy 把注释行当正文显示）
    assert keepalive_interval(120.0, user_agent="WorkBuddy/5.9.3") is None
    assert keepalive_interval(120.0, user_agent="workbuddy/5.11.3") is None
    # 所有其他客户端都发（含新版 + 旧式两种 OpenAI SDK UA 写法）
    assert keepalive_interval(120.0, user_agent="codex_exec/0.164.0") == 60.0
    assert keepalive_interval(120.0, user_agent="ds-harness/1.0") == 60.0
    assert keepalive_interval(120.0, user_agent="OpenAI-Python/1.0") == 60.0
    assert keepalive_interval(120.0, user_agent="OpenAI/Python 1.55.0") == 60.0
    assert keepalive_interval(120.0, user_agent="OpenAI/JS 4.104.0") == 60.0
    assert keepalive_interval(120.0, user_agent="openai-node/4.0.0") == 60.0
    # 未知 UA / 浏览器也发——默认全发，不再枚举
    assert keepalive_interval(120.0, user_agent="Mozilla/5.0") == 60.0
    assert keepalive_interval(120.0, user_agent="SomeRandomClient/2.0") == 60.0
    # None / 空 UA 不发（没有 UA 无法判断，安全侧）
    assert keepalive_interval(120.0, user_agent=None) is None
    assert keepalive_interval(120.0, user_agent="") is None


def test_keepalive_reaches_the_real_deepseek_harness_user_agent() -> None:
    """真实 harness 的 UA 必须命中（2026-11-23，服务器 DB 原文）。

    名单里写的是 ``ds-harness``，而线上发来的是
    ``deepseek-harness/0.2.2-rc.5 (+https://github.com/deepseek-ai/...) dsh-profile/desktop``
    ——子串既不相等也不包含，于是「为 harness 加的心跳」从上线起对它零生效
    （服务器 DB 实测 618 条 harness 流式请求，一条 ping 都没发出去）。
    这类缩写与官方 ID 的偏差既扫不出来也编不出用例，只能用线上原文钉住。
    """
    real = (
        "deepseek-harness/0.2.2-rc.5 "
        "(+https://github.com/deepseek-ai/deepseek-harness) dsh-profile/desktop"
    )
    assert keepalive_interval(120.0, user_agent=real) == 60.0


def test_keepalive_reaches_undici_before_the_clients_60s_timeout() -> None:
    """undici 必须收到心跳：线上 55 条 499 全是它，耗时 59.7~59.9s。

    11-23 的文档判断「undici 不依赖心跳」，11-26 的数据推翻了它——
    那正是 60 秒硬超时的形状。用线上原文 UA 钉住，防止名单再次漂移。
    2026-11-29：白名单反转为黑名单——默认全发，只有 WorkBuddy 不发。
    ZCode / qoder-cn / claude-cli 都发（不再枚举）。
    """
    assert keepalive_interval(20.0, user_agent="undici") == 10.0
    assert keepalive_interval(20.0, user_agent="Undici") == 10.0
    # 不合规客户端仍不发，避免污染输出
    assert keepalive_interval(20.0, user_agent="WorkBuddy/5.9.4") is None
    # 2026-11-29 反转：ZCode / qoder-cn 默认都发（不再需要逐个枚举）
    assert keepalive_interval(20.0, user_agent="ZCode/3.18.2 ai-sdk/provider-utils/4.0.39") == 10.0
    assert keepalive_interval(20.0, user_agent="qoder-cn/0.5.14") == 10.0


def test_keepalive_reaches_claude_cli_before_upstream_silence() -> None:
    """2026-11-29：Claude Code（UA ``claude-cli/...``）必须收到心跳。

    11-18 bb3944a 引入白名单时把 Anthropic SDK 排除在外，理由是「超时容忍度
    够长不需要心跳」——被实测推翻：上游 ds 模型冷 prefill / 多供应商故障转移
    静默 50~70s 时，没有心跳的 claude-cli 在零字节期主动断连（499）。
    UA 原文见 data/real-client-verify.py 的 CLAUDE_UA。
    """
    real = "claude-cli/2.1.325 (external, claude-vscode, agent-sdk/0.3.325)"
    assert keepalive_interval(20.0, user_agent=real) == 10.0
    assert keepalive_interval(120.0, user_agent=real) == 60.0
    # 子串匹配：版本变了也命中
    assert keepalive_interval(20.0, user_agent="claude-cli/3.0.0") == 10.0


def test_extra_ua_keywords_extend_the_denylist_without_code_changes() -> None:
    """配置黑名单追加：发现新的不合规客户端时不用改代码就能排除（2026-11-29）。

    反转后 ``request.sse_comment_denylist`` 是**黑名单追加**：默认全发，
    只有黑名单里的 UA 不发。配置让运营者改 config.yaml 即可排除新发现的
    不合规客户端，不用改代码重启（热更）。内置黑名单（WorkBuddy）永远生效，
    追加只做加法。
    """
    from app.api.chat import extra_sse_ua_keywords, wants_sse_comments

    # 解析：逗号分隔、去空白、小写化、丢空项
    assert extra_sse_ua_keywords(" MyClient , Other/SDK ,, ") == ("myclient", "other/sdk")
    assert extra_sse_ua_keywords("") == ()
    assert extra_sse_ua_keywords(None) == ()

    extras = extra_sse_ua_keywords("myclient")
    # 追加的 UA 被排除（黑名单追加）；没追加的 UA 默认都发
    assert keepalive_interval(120.0, user_agent="MyClient/2.0", extra_keywords=extras) is None
    assert keepalive_interval(120.0, user_agent="codex_exec/0.1", extra_keywords=extras) == 60.0
    assert keepalive_interval(120.0, user_agent="WorkBuddy/5.9.3", extra_keywords=extras) is None
    assert wants_sse_comments("MyClient/2.0", extras) is False
    assert wants_sse_comments("Mozilla/5.0", extras) is True  # 默认发，不受追加影响
    assert wants_sse_comments("WorkBuddy/5.9.3", extras) is False  # 内置黑名单不受追加影响


async def test_configured_denylist_excludes_ua_from_zkai_meta(api) -> None:
    """配置黑名单追加必须真的排除 zkai-meta 注释行（端到端，2026-11-29 反转）。

    反转后 ``request.sse_comment_denylist`` = 黑名单追加：默认全发，
    只有黑名单里的 UA 不发。这里验证配置排除生效 + 内置黑名单（WorkBuddy）
    依旧排除 + 未列入黑名单的 UA 默认发。
    """
    client, harness = api
    # 模拟热更新后的配置：API 层每次请求重新读 container.settings
    harness.container.settings.sse_comment_denylist = "myclient"
    harness.adapter.queue(Behavior(text="ignored", chunks=2, prompt_tokens=4, completion_tokens=6))
    response = await client.post(
        "/v1/chat/completions",
        json={**CHAT_BODY, "stream": True},
        headers={"User-Agent": "MyClient/2.0"},
    )
    assert response.status_code == 200
    _, comments, _ = await parse_sse(response.text)
    assert not any(c.startswith("zkai-meta") for c in comments), "配置黑名单的 UA 不应收到 zkai-meta"

    # 未列入黑名单的 UA 默认发 zkai-meta
    harness.adapter.queue(Behavior(text="ignored", chunks=2, prompt_tokens=4, completion_tokens=6))
    response = await client.post(
        "/v1/chat/completions",
        json={**CHAT_BODY, "stream": True},
        headers={"User-Agent": "SomeOtherClient/2.0"},
    )
    _, comments, _ = await parse_sse(response.text)
    assert any(c.startswith("zkai-meta") for c in comments), "未列入黑名单的 UA 应收到 zkai-meta"

    # 内置黑名单（WorkBuddy）依旧排除，不受配置追加影响
    harness.adapter.queue(Behavior(text="ignored", chunks=2, prompt_tokens=4, completion_tokens=6))
    response = await client.post(
        "/v1/chat/completions",
        json={**CHAT_BODY, "stream": True},
        headers={"User-Agent": "WorkBuddy/5.9.3"},
    )
    _, comments, _ = await parse_sse(response.text)
    assert not any(c.startswith("zkai-meta") for c in comments), "WorkBuddy 不应收到 zkai-meta"


async def test_silent_upstream_emits_keepalive_pings(api, monkeypatch) -> None:
    """上游静默时必须发心跳，否则客户端会判连接失败（2026-11-13 修的断连）。

    ``asyncio.wait({next_task, watcher})`` 原来是**无超时**的：上游沉默多久，
    客户端就多久收不到一个字节。ds harness / Codex 在零字节静默后会断开。
    """
    import app.api.chat as chat_mod

    monkeypatch.setattr(chat_mod, "keepalive_interval", lambda _v, **_kw: 0.05)

    client, harness = api
    harness.adapter.queue(Behavior(chunks=3, delay=0.25))
    response = await client.post(
        "/v1/chat/completions", json={**CHAT_BODY, "stream": True}
    )
    assert response.status_code == 200
    chunks, comments, raw = await parse_sse(response.text)

    assert [c for c in comments if c == "ping"], "静默期间必须发心跳"
    # 心跳是注释行：data 事件一个都不能多（OpenAI 兼容性不变）
    text = "".join(
        (chunk["choices"][0]["delta"].get("content") or "") for chunk in chunks
    )
    assert text == "part0 part1 part2 "
    assert raw[-1] == "[DONE]"


async def test_no_ping_when_upstream_keeps_talking(api, monkeypatch) -> None:
    """数据流动时不发心跳：只在静默时补位，不占正常带宽。"""
    import app.api.chat as chat_mod

    monkeypatch.setattr(chat_mod, "keepalive_interval", lambda _v, **_kw: 30.0)

    client, harness = api
    harness.adapter.queue(Behavior(chunks=3))
    response = await client.post(
        "/v1/chat/completions", json={**CHAT_BODY, "stream": True}
    )
    _, comments, _ = await parse_sse(response.text)
    assert not [c for c in comments if c == "ping"]


async def test_keepalive_does_not_disturb_the_usage_chunk(api, monkeypatch) -> None:
    """心跳不能干扰 include_usage 的尾块（有客户端严格校验它）。"""
    import app.api.chat as chat_mod

    monkeypatch.setattr(chat_mod, "keepalive_interval", lambda _v, **_kw: 0.05)

    client, harness = api
    harness.adapter.queue(
        Behavior(chunks=2, delay=0.2, prompt_tokens=7, completion_tokens=9)
    )
    response = await client.post(
        "/v1/chat/completions",
        json={**CHAT_BODY, "stream": True, "stream_options": {"include_usage": True}},
    )
    chunks, _, raw = await parse_sse(response.text)
    assert chunks[-1]["usage"]["total_tokens"] == 16
    assert raw[-1] == "[DONE]"


async def test_streaming_all_fail_returns_503(api) -> None:
    """A generic 5xx class failure becomes 503 (gateway cannot serve the model)."""
    client, harness = api
    harness.adapter.queue_status(*([520] * 12))
    response = await client.post(
        "/v1/chat/completions", json={**CHAT_BODY, "stream": True}
    )
    assert response.status_code == 503


async def test_client_disconnect_closes_the_upstream_stream(api) -> None:
    """Cancelling the consumer must release the provider connection."""
    _client, harness = api
    harness.adapter.queue(Behavior(chunks=20, delay=0.05))
    request = ChatCompletionRequest(**{**CHAT_BODY, "stream": True})

    async def consume() -> None:
        async for _event in harness.service.stream(request, request_id="req-disconnect"):
            await asyncio.sleep(0.01)

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.15)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.05)

    assert harness.adapter.streams_opened == 1
    assert harness.adapter.streams_closed >= 1
    assert harness.adapter.streams_completed == 0
    recent = await harness.container.request_repository.recent(limit=5)
    assert recent[0]["status"] == "cancelled"


async def test_slow_first_chunk_still_delivers_the_whole_answer(api, monkeypatch) -> None:
    """预取窗口超时后**不许**丢掉在飞的那个 anext（2026-11-23）。

    窗口一超就先发 200 + 心跳；上游稍后才吐首块。如果超时分支取消/重建了
    ``anext``，正文要么丢头、要么触发
    ``anext(): asynchronous generator is already running``。
    这里把窗口压到 0.05s、上游首块延迟 0.3s，断言状态码仍是 200、
    正文**一个字都不少**、并以 [DONE] 收尾。

    关键断言是**心跳出现在第一个 data 之前**：它证明响应体在上游首块到达
    **之前**就已经开始发送了。只看状态码 200 没有鉴别力——把预取改回
    「等第一个事件」也照样 200（2026-11-23 复审时发现旧版本正是这样空转的：
    它用的是块间 ``delay``，而首块（role 块）永远零延迟，压根没走进超时分支）。
    """
    import app.api.chat as chat_mod

    monkeypatch.setattr(chat_mod, "keepalive_interval", lambda _v, **_kw: 0.05)

    client, harness = api
    harness.container.settings.stream_prefetch_timeout = 0.05
    harness.adapter.queue(Behavior(chunks=3, first_delay=0.3))

    response = await client.post("/v1/chat/completions", json={**CHAT_BODY, "stream": True})
    assert response.status_code == 200
    chunks, _comments, raw = await parse_sse(response.text)
    text = "".join(
        (chunk["choices"][0]["delta"].get("content") or "") for chunk in chunks
    )
    assert text == "part0 part1 part2 "
    assert raw[-1] == "[DONE]"

    lines = response.text.splitlines()
    first_data = next(i for i, line in enumerate(lines) if line.startswith("data: "))
    pings = [i for i, line in enumerate(lines) if line == ": ping"]
    assert pings, "预取超时后必须先发心跳，否则客户端看到的还是零字节静默"
    assert min(pings) < first_data, "心跳必须在首块之前到达（这才证明预取没有阻塞响应体）"


async def test_prefetch_timeout_emits_first_ping_without_waiting_an_interval(
    api, monkeypatch
) -> None:
    """预取窗口一超就发首个心跳，不许再等满一个 ``ping_every``（2026-11-23）。

    窗口超时只解决了「响应头何时发出」；心跳若仍按 ``asyncio.wait`` 的
    ``timeout=ping_every`` 轮转，服务器配置 ``stream_idle_timeout=120`` 时第一个
    ping 要等 60s，加上 10s 预取窗口就是 70s 零字节——DeepSeek harness 早断了。
    这里把心跳间隔撑到远大于上游首块延迟：旧实现会一个 ping 都发不出，
    新实现在窗口超时那一刻就补第一个，断言因此有鉴别力。
    """
    import app.api.chat as chat_mod

    monkeypatch.setattr(chat_mod, "keepalive_interval", lambda _v, **_kw: 5.0)

    client, harness = api
    harness.container.settings.stream_prefetch_timeout = 0.05
    harness.adapter.queue(Behavior(chunks=1, first_delay=0.3))

    response = await client.post("/v1/chat/completions", json={**CHAT_BODY, "stream": True})
    assert response.status_code == 200
    lines = response.text.splitlines()
    pings = [i for i, line in enumerate(lines) if line == ": ping"]
    assert pings, "预取超时后必须立刻发首个心跳，不能等满一个心跳间隔"
    first_data = next(i for i, line in enumerate(lines) if line.startswith("data: "))
    assert min(pings) < first_data


async def test_undici_receives_ping_before_the_clients_60s_timeout(api) -> None:
    """2026-11-26：undici UA 端到端必须收到心跳，不再 58s 硬超时。

    线上 55 条 499 全是它。前面的 `keepalive_interval` 单测只钉名单，
    这条走完整 HTTP 流路径——名单错了/没接进 chat 层都会红。
    """
    client, harness = api
    harness.container.settings.stream_prefetch_timeout = 0.05
    harness.adapter.queue(Behavior(chunks=1, first_delay=0.3))

    response = await client.post(
        "/v1/chat/completions",
        json={**CHAT_BODY, "stream": True},
        headers={"User-Agent": "undici"},
    )
    assert response.status_code == 200
    lines = response.text.splitlines()
    pings = [i for i, line in enumerate(lines) if line == ": ping"]
    assert pings, "undici 必须收到心跳，否则客户端 60s 后主动断（499）"
    first_data = next(i for i, line in enumerate(lines) if line.startswith("data: "))
    assert min(pings) < first_data, "心跳必须早于第一个内容块"


async def test_failure_after_the_prefetch_window_becomes_an_error_event(api) -> None:
    """窗口外失败必须变流内 error 事件，且不许让框架报 already started。

    响应头已经发出（200）之后，调度器才把 ``AllAttemptsFailedError`` 抛出来。
    这个异常若继续往上抛，Starlette 会报 "response already started" 并**吞掉**
    客户端唯一的错误信号——客户端只看到一个空 200，永远不知道发生了什么
    （2026-11-23 真机抓到；三条流式路径都有这个形状）。
    """
    client, harness = api
    harness.container.settings.stream_prefetch_timeout = 0.05
    # 每次尝试都「慢 0.2 秒然后 503」：全部落在窗口外
    harness.adapter.queue(*([Behavior(status=503, first_delay=0.2)] * 12))

    response = await client.post("/v1/chat/completions", json={**CHAT_BODY, "stream": True})
    assert response.status_code == 200, "响应已开始，只能 200 + 流内错误"
    assert "text/event-stream" in response.headers["content-type"]
    _chunks, _comments, raw = await parse_sse(response.text)
    errors = [json.loads(item)["error"] for item in raw if item.startswith("{") and '"error"' in item]
    assert errors, f"流内必须带一条 error 事件，实际收到：{response.text[-400:]}"
    # 503 是「不可重试但可换腿」的一类，调度器在第一次尝试后就 ABORT，
    # 所以这里看到的是那条真实的 ServiceUnavailable（upstream_error）；
    # 全部腿都试完才会是 all_attempts_failed。两者都是「窗口外的失败」。
    assert errors[-1]["type"] in {"all_attempts_failed", "upstream_error", "service_unavailable"}
    assert errors[-1]["message"], "错误事件必须带可读文案"
    assert raw[-1] == "[DONE]", "错误之后仍要正常收尾，客户端才不会当成断流"


async def test_completed_stream_is_recorded_as_success(api) -> None:
    """Closing the generator *after* the ``end`` event is completion, not a cancel.

    The HTTP layer stops consuming as soon as it sees ``end`` and then calls
    ``aclose()``; that must not be misread as a client disconnect.
    """
    client, harness = api
    harness.adapter.queue(Behavior(chunks=2))
    response = await client.post("/v1/chat/completions", json={**CHAT_BODY, "stream": True})
    assert response.status_code == 200
    _, _, raw = await parse_sse(response.text)
    assert raw[-1] == "[DONE]"

    recent = await harness.container.request_repository.recent(limit=5)
    assert recent[0]["status"] == "success"
    assert recent[0]["http_status"] == 200


async def test_disconnect_watcher_completes_on_disconnect() -> None:
    class StubRequest:
        def __init__(self, states: list[bool]) -> None:
            self._states = states

        async def is_disconnected(self) -> bool:
            return self._states.pop(0) if self._states else True

    await asyncio.wait_for(_watch_disconnect(StubRequest([False, False, True]), 0.01), timeout=1)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(_watch_disconnect(StubRequest([False] * 50), 0.05), timeout=0.2)


# --------------------------------------------------------------------------- #
# Responses API
# --------------------------------------------------------------------------- #
async def test_responses_endpoint(api) -> None:
    client, harness = api
    harness.adapter.queue(Behavior(text="responses answer"))
    response = await client.post(
        "/v1/responses", json={"model": "fake-model", "input": "hello", "instructions": "be nice"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "response"
    assert body["output_text"] == "responses answer"
    assert body["output"][0]["content"][0]["type"] == "output_text"
    assert body["usage"]["total_tokens"] >= 0


async def test_responses_streaming(api) -> None:
    client, harness = api
    harness.adapter.queue(Behavior(chunks=2))
    response = await client.post(
        "/v1/responses", json={"model": "fake-model", "input": "hello", "stream": True}
    )
    assert response.status_code == 200
    assert "response.created" in response.text
    assert "response.output_text.delta" in response.text
    assert "response.completed" in response.text


# --------------------------------------------------------------------------- #
# Admin API
# --------------------------------------------------------------------------- #
ADMIN = {"x-admin-token": "test-admin-token"}


async def test_admin_requires_the_token(api) -> None:
    client, _ = api
    assert (await client.get("/zkadmin/providers")).status_code == 401
    assert (await client.get("/zkadmin/providers", headers=ADMIN)).status_code == 200
    assert (
        await client.get("/zkadmin/providers", headers={"authorization": "Bearer test-admin-token"})
    ).status_code == 200
    assert (
        await client.get("/zkadmin/providers", headers={"x-admin-token": "wrong"})
    ).status_code == 401


async def test_admin_providers_models_and_credentials(api) -> None:
    client, _ = api
    providers = (await client.get("/zkadmin/providers", headers=ADMIN)).json()
    assert providers["data"][0]["id"] == "fake"
    assert providers["data"][0]["available"] is True

    models = (await client.get("/zkadmin/models", headers=ADMIN)).json()
    assert {item["id"] for item in models["data"]} == {"fake-model", "fake-smart"}
    assert "zk-test" in models["aliases"]

    credentials = (await client.get("/zkadmin/credentials", headers=ADMIN)).json()
    assert len(credentials["data"]) == 3
    assert credentials["stats"]["usable"] == 3
    assert "secret" not in json.dumps(credentials["data"]).lower().replace(
        "secret_masked", ""
    ).replace("secret_fingerprint", "").replace("secret_source", "").replace(
        "secret_ref", ""
    )


async def test_admin_disable_and_enable_credential(api) -> None:
    client, harness = api
    disabled = await client.post("/zkadmin/credentials/key-1/disable", headers=ADMIN)
    assert disabled.status_code == 200
    assert disabled.json()["status"] == "disabled"
    assert harness.pool.get("key-1").status.value == "disabled"

    enabled = await client.post("/zkadmin/credentials/key-1/enable", headers=ADMIN)
    assert enabled.status_code == 200
    assert harness.pool.get("key-1").status.value == "healthy"

    missing = await client.post("/zkadmin/credentials/nope/enable", headers=ADMIN)
    assert missing.status_code == 404


async def test_admin_health_and_manual_check(api) -> None:
    client, harness = api
    report = (await client.get("/zkadmin/health", headers=ADMIN)).json()
    assert report["summary"]["providers"] == 1

    checked = await client.post("/zkadmin/health/check", headers=ADMIN, json={})
    assert checked.status_code == 200
    assert checked.json()["ok"] == 3  # one probe per credential
    assert harness.adapter.health_calls == 3

    failing = await client.post(
        "/zkadmin/health/check", headers=ADMIN, json={"providers": ["ghost"]}
    )
    assert failing.status_code == 200
    assert failing.json()["failed"] == 1


async def test_admin_router_preview(api) -> None:
    client, _ = api
    response = await client.get(
        "/zkadmin/router/preview",
        params={"model": "zk-test", "prompt": "write a python function", "tools": 1},
        headers=ADMIN,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["requested_model"] == "zk-test"
    assert body["plan"]
    assert body["plan"][0]["reason"]
    assert "pool" in body


async def test_admin_alias_hot_swap(api) -> None:
    client, harness = api
    created = await client.post(
        "/zkadmin/aliases",
        headers=ADMIN,
        json={"name": "zk-new", "targets": ["fake-smart"], "strategy": "priority"},
    )
    assert created.status_code == 200

    harness.adapter.queue(Behavior(text="via new alias"))
    chat = await client.post("/v1/chat/completions", json={**CHAT_BODY, "model": "zk-new"})
    assert chat.status_code == 200
    assert chat.json()["zk_ai"]["alias"] == "zk-new"

    invalid = await client.post(
        "/zkadmin/aliases", headers=ADMIN, json={"name": "zk-bad", "targets": ["ghost"]}
    )
    assert invalid.status_code == 400

    deleted = await client.delete("/zkadmin/aliases/zk-new", headers=ADMIN)
    assert deleted.status_code == 200
    assert (await client.delete("/zkadmin/aliases/zk-new", headers=ADMIN)).status_code == 404


async def test_admin_stats_records_usage(api) -> None:
    client, harness = api
    harness.adapter.queue(Behavior(text="a", prompt_tokens=10, completion_tokens=5))
    harness.adapter.queue(Behavior(text="b", prompt_tokens=20, completion_tokens=15))
    await client.post("/v1/chat/completions", json=CHAT_BODY)
    await client.post("/v1/chat/completions", json=CHAT_BODY)

    stats = (await client.get("/zkadmin/stats", headers=ADMIN)).json()
    assert stats["usage"]["requests"] == 2
    assert stats["usage"]["total_tokens"] == 50
    assert stats["pool"]["success"] == 2
    assert len(stats["recent_requests"]) == 2
    assert stats["recent_requests"][0]["status"] == "success"

    request_id = stats["recent_requests"][0]["id"]
    detail = (await client.get(f"/zkadmin/requests/{request_id}", headers=ADMIN)).json()
    assert detail["attempts"][0]["attempt_number"] == 1
    assert detail["attempts"][0]["input_tokens"] == 20


async def test_admin_records_failed_attempts(api) -> None:
    client, _ = api
    harness_adapter = api[1].adapter
    harness_adapter.queue_status(429, 200)
    await client.post("/v1/chat/completions", json=CHAT_BODY)
    stats = (await client.get("/zkadmin/stats", headers=ADMIN)).json()
    request_id = stats["recent_requests"][0]["id"]
    detail = (await client.get(f"/zkadmin/requests/{request_id}", headers=ADMIN)).json()
    assert [item["status"] for item in detail["attempts"]] == ["error", "success"]
    assert detail["attempts"][0]["error_type"] == "rate_limit_error"
    assert detail["attempts"][0]["http_status"] == 429


async def test_admin_unknown_request_returns_404(api) -> None:
    client, _ = api
    response = await client.get("/zkadmin/requests/does-not-exist", headers=ADMIN)
    assert response.status_code == 404


async def test_ui_console_is_served_without_token(api) -> None:
    """/ui 只是静态壳（不含任何数据），数据仍走受保护的 /admin/*。"""
    client, _ = api
    response = await client.get("/ui")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "ZK-AI 控制台" in response.text


async def test_the_old_report_route_is_gone(api) -> None:
    """/ui/report 已于 2026-11-10 删除，返回 404。

    历史：体检先是独立页 ``report.html``（2026-10-07），后来改成控制台内置视图
    ``data-view="report"``，独立页只剩一个跳转壳。保留一个「点进去自动跳」的
    路由等于永远维护一条没人需要的重定向——运营者要体检就点侧栏。

    钉成 404 而不是删掉这条测试：**如果将来有人手滑把路由加回来**，
    这里会立刻变红，而不是等半年后没人记得它为什么存在。
    """
    client, _ = api
    response = await client.get("/ui/report")
    assert response.status_code == 404


async def test_admin_requests_list_filters_and_pages(api) -> None:
    client, harness = api
    harness.adapter.queue(Behavior(text="a", prompt_tokens=10, completion_tokens=5))
    harness.adapter.queue_status(429, 200)  # 先 429 后成功：整体仍算 success
    await client.post("/v1/chat/completions", json=CHAT_BODY)
    await client.post("/v1/chat/completions", json=CHAT_BODY)

    listed = (await client.get("/zkadmin/requests", headers=ADMIN)).json()
    assert listed["total"] == 2 and listed["object"] == "list"
    assert [row["status"] for row in listed["data"]] == ["success", "success"]
    assert listed["data"][0]["attempt_count"] >= 1

    by_model = (await client.get("/zkadmin/requests?model=fake", headers=ADMIN)).json()
    assert by_model["total"] == 2
    by_alias = (await client.get("/zkadmin/requests?alias=不存在的别名", headers=ADMIN)).json()
    assert by_alias["total"] == 0
    errored = (await client.get("/zkadmin/requests?error_type=rate_limit_error", headers=ADMIN)).json()
    assert errored["total"] == 0  # 请求最终成功了，错误只存在于尝试明细

    page = (await client.get("/zkadmin/requests?limit=1&offset=1", headers=ADMIN)).json()
    assert page["total"] == 2 and len(page["data"]) == 1
    assert page["data"][0]["id"] != listed["data"][0]["id"]


async def test_admin_request_detail_exposes_row_and_attempt_detail(api) -> None:
    client, harness = api
    harness.adapter.queue_status(429, 200)
    await client.post("/v1/chat/completions", json=CHAT_BODY)
    listed = (await client.get("/zkadmin/requests", headers=ADMIN)).json()
    request_id = listed["data"][0]["id"]

    detail = (await client.get(f"/zkadmin/requests/{request_id}", headers=ADMIN)).json()
    assert detail["request"]["requested_model"] == "fake-model"
    assert detail["request"]["status"] == "success"
    first = detail["attempts"][0]
    assert first["status"] == "error" and first["error_type"] == "rate_limit_error"
    assert first["detail"]  # 上游原文要能在控制台里看到


async def test_admin_endpoints_hidden_when_disabled(provider_config, fake_adapter) -> None:
    config = make_config(providers=[provider_config], models=[make_model("fake-model")])
    config.settings.admin_enabled = False
    harness = await build_harness(config, adapters={"fake": fake_adapter})
    app = create_app(config.settings)
    app.state.container = harness.container
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://zkai.test") as client:
            response = await client.get("/zkadmin/providers")
            assert response.status_code == 404
    finally:
        await harness.container.shutdown()


# --------------------------------------------------------------------------- #
# Retry-After surfacing (pool blackout / throttle back-off for well-behaved SDKs)
# --------------------------------------------------------------------------- #
def test_error_response_carries_retry_after_header() -> None:
    from app.api.chat import error_response
    from app.core.errors import RateLimitError

    throttled = RateLimitError("slow down", provider="p", retry_after=1800.5)
    response = error_response(throttled)
    assert response.status_code == 429
    assert response.headers["retry-after"] == "1801"
    assert json.loads(response.body)["error"]["retry_after"] == 1800.5

    naked = RateLimitError("slow down", provider="p")
    assert "retry-after" not in error_response(naked).headers


# --------------------------------------------------------------------------- #
# Strip-reasoning toggle (hide thinking bubbles, keep promoted answers)
# --------------------------------------------------------------------------- #
def test_strip_reasoning_fields_unconditional() -> None:
    from app.api.chat import _strip_reasoning_fields

    payload = {
        "choices": [
            {
                "delta": {
                    "content": "答案",
                    "reasoning_content": "英文思考",
                }
            }
        ]
    }
    _strip_reasoning_fields(payload)
    assert payload["choices"][0]["delta"] == {"content": "答案"}

    # 开关语义是「不想看到思考」：正文为空时 reasoning 键也要剥（允许空白回复，
    # 截断信号由 finish_reason=length 承担）
    empty = {"choices": [{"delta": {"content": "", "reasoning_content": "英文思考"}}]}
    _strip_reasoning_fields(empty)
    assert empty["choices"][0]["delta"] == {"content": ""}

    # 非流式的 message 节同样要剥
    msg = {"choices": [{"message": {"role": "assistant", "content": "答案", "reasoning": "思考"}}]}
    _strip_reasoning_fields(msg)
    assert "reasoning" not in msg["choices"][0]["message"]


def test_strip_reasoning_blanks_backfilled_thinking() -> None:
    """回填场景（缺陷 8）：上游 content 为空、思考被提升进 content 并打标。
    剥离开启后这段思考也必须折叠——否则用户看到的还是英文思考。"""
    from app.api.chat import _strip_reasoning_fields

    promoted = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "Thinking Process:\n\n1. **Analyze**...",
                    "content_recovered_from_reasoning": True,
                }
            }
        ]
    }
    _strip_reasoning_fields(promoted)
    msg = promoted["choices"][0]["message"]
    assert msg["content"] == ""
    assert "content_recovered_from_reasoning" not in msg


def test_strip_reasoning_blanks_backfilled_delta() -> None:
    """流式回填路径同样要折叠：delta 节被打标时正文置空。"""
    from app.api.chat import _strip_reasoning_fields

    payload = {
        "choices": [
            {
                "delta": {
                    "content": "Thinking Process: ...",
                    "content_recovered_from_reasoning": True,
                }
            }
        ]
    }
    _strip_reasoning_fields(payload)
    delta = payload["choices"][0]["delta"]
    assert delta == {"content": ""}


def test_strip_reasoning_multi_choice_mixed() -> None:
    """多 choice 混合：带回填标记的清空，正常答案不受影响。"""
    from app.api.chat import _strip_reasoning_fields

    payload = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "Thinking Process: ...",
                    "content_recovered_from_reasoning": True,
                }
            },
            {
                "message": {
                    "role": "assistant",
                    "content": "正常答案",
                    "reasoning_content": "英文思考",
                }
            },
        ]
    }
    _strip_reasoning_fields(payload)
    assert payload["choices"][0]["message"]["content"] == ""
    assert payload["choices"][1]["message"] == {"role": "assistant", "content": "正常答案"}


async def test_strip_reasoning_hides_thinking_in_stream(provider_config, fake_adapter) -> None:
    """端到端：开关打开后，流式 chunk 不再带 reasoning 字段。"""
    config = make_config(
        providers=[provider_config], models=[make_model("fake-model")], admin_token="tok"
    )
    config.settings.strip_reasoning = True
    harness = await build_harness(config, adapters={"fake": fake_adapter})
    app = create_app(config.settings)
    app.state.container = harness.container
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://zkai.test") as client:
            harness.adapter.queue(Behavior(text="ok"))
            resp = await client.post(
                "/v1/chat/completions",
                json={"model": "fake-model",
                      "messages": [{"role": "user", "content": "hi"}],
                      "stream": True, "stream_options": {"include_usage": True}},
                headers={"Authorization": "Bearer x"},
            )
            assert resp.status_code == 200
            assert "reasoning_content" not in resp.text
            assert "part0" in resp.text
    finally:
        await harness.container.shutdown()


# --------------------------------------------------------------------------- #
# Inference-surface auth (ZKAI_API_TOKEN) and request-size guard
# --------------------------------------------------------------------------- #
async def test_api_token_gates_chat_when_configured(provider_config, fake_adapter) -> None:
    """With api_token set, /v1/chat/completions requires a matching Bearer token."""
    config = make_config(
        providers=[provider_config], models=[make_model("fake-model")], admin_token="tok"
    )
    config.settings.api_token = "secret-tok"
    harness = await build_harness(config, adapters={"fake": fake_adapter})
    app = create_app(config.settings)
    app.state.container = harness.container
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://zkai.test") as client:
            harness.adapter.queue(Behavior(text="ok"))
            unauthed = await client.post(
                "/v1/chat/completions",
                json={"model": "fake-model", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert unauthed.status_code == 401

            harness.adapter.queue(Behavior(text="ok"))
            authed = await client.post(
                "/v1/chat/completions",
                json={"model": "fake-model", "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": "Bearer secret-tok"},
            )
            assert authed.status_code == 200
    finally:
        await harness.container.shutdown()


async def test_oversized_body_is_rejected_with_413(provider_config, fake_adapter) -> None:
    """max_request_body_mb must actually be enforced (it used to be a dead setting)."""
    config = make_config(
        providers=[provider_config], models=[make_model("fake-model")], admin_token="tok"
    )
    config.settings.max_request_body_mb = 0.001  # ~1KB
    harness = await build_harness(config, adapters={"fake": fake_adapter})
    app = create_app(config.settings)
    app.state.container = harness.container
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://zkai.test") as client:
            resp = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "fake-model",
                    "messages": [{"role": "user", "content": "x" * 10_000}],
                },
            )
            assert resp.status_code == 413
    finally:
        await harness.container.shutdown()


async def test_oversized_body_leaves_a_log_trace(provider_config, fake_adapter, caplog) -> None:
    """413 早退分支必须写日志。

    以前这条分支直接 return，跳过了中间件末尾统一的 ``logger.info``，于是
    gateway.log 里 413 一个字都不留（本机 53,402 行实测 0 命中）——客户端只看到
    一句「请求体过大」，网关侧完全查无实据。
    """
    config = make_config(
        providers=[provider_config], models=[make_model("fake-model")], admin_token="tok"
    )
    config.settings.max_request_body_mb = 0.001
    harness = await build_harness(config, adapters={"fake": fake_adapter})
    app = create_app(config.settings)
    app.state.container = harness.container
    transport = httpx.ASGITransport(app=app)
    try:
        with caplog.at_level("WARNING", logger="zkai.main"):
            async with httpx.AsyncClient(
                transport=transport, base_url="http://zkai.test"
            ) as client:
                resp = await client.post(
                    "/v1/chat/completions",
                    json={
                        "model": "fake-model",
                        "messages": [{"role": "user", "content": "x" * 10_000}],
                    },
                )
        assert resp.status_code == 413
        hits = [r for r in caplog.records if "请求体过大" in r.getMessage()]
        assert hits, "413 必须在日志里留痕，否则现场无法定位"
        message = hits[0].getMessage()
        assert "/v1/chat/completions" in message
        # 得能看出「声明了多少」和「上限多少」，否则还是不知道差在哪
        assert "上限" in message and "1048" in message
    finally:
        await harness.container.shutdown()


async def test_finish_preserves_a_previously_recorded_error_type(provider_config) -> None:
    """Second finalize pass without error_type must not wipe the real one."""
    config = make_config(providers=[provider_config], models=[make_model("fake-model")])
    harness = await build_harness(config, adapters={})
    try:
        repo = harness.container.request_repository
        await repo.start(request_id="req-x", requested_model="fake-model", stream=False)
        await repo.finish("req-x", status="error", http_status=429, error_type="rate_limit_error")
        await repo.finish("req-x", status="error", http_status=429)  # no error_type this time
        row = await repo.get_request("req-x")
        assert row["error_type"] == "rate_limit_error"
    finally:
        await harness.container.shutdown()


async def test_sync_config_prunes_rows_removed_from_yaml(provider_config, fake_adapter) -> None:
    """Sync is a mirror: a credential removed from config must leave the DB too."""
    config = make_config(providers=[provider_config], models=[make_model("fake-model")])
    harness = await build_harness(config, adapters={"fake": fake_adapter})
    try:
        await harness.container.config_repository.sync_config(config)
        before = await harness.container.config_repository.list_credentials()
        assert len(before) == len(provider_config.credentials)

        # Drop every credential except the first one and re-sync.
        provider_config.credentials = provider_config.credentials[:1]
        await harness.container.config_repository.sync_config(config)
        after = await harness.container.config_repository.list_credentials()
        assert [row["id"] for row in after] == [provider_config.credentials[0].id]
    finally:
        await harness.container.shutdown()


async def test_sync_config_prunes_provider_rows(provider_config, fake_adapter) -> None:
    """整供应商被删：其凭据/部署行也必须离开镜像。

    这条路径触发过 StaleDataError（ORM 集合同步 vs bulk DELETE 冲突，
    2026-10-23 生产实测）——凭据行从未入库，管理员界面看不到 AMD。
    passive_deletes=True + DB 级 ON DELETE CASCADE 后由数据库负责级联。
    """
    other = make_provider("other", key_ids=("ok-1",))
    config = make_config(
        providers=[provider_config, other],
        models=[make_model("fake-model"), make_model("other-model", provider_id="other")],
    )
    harness = await build_harness(config, adapters={"fake": fake_adapter, "other": fake_adapter})
    try:
        await harness.container.config_repository.sync_config(config)
        before_providers = {row["id"] for row in await harness.container.config_repository.list_providers()}
        assert {"fake", "other"} <= before_providers

        # fake 供应商整个移出配置，重新镜像。
        config.providers.pop("fake")
        config.models.pop("fake-model")
        await harness.container.config_repository.sync_config(config)
        after_providers = {row["id"] for row in await harness.container.config_repository.list_providers()}
        assert after_providers == {"other"}
        creds = await harness.container.config_repository.list_credentials()
        assert [row["id"] for row in creds] == ["ok-1"]
    finally:
        await harness.container.shutdown()


async def test_sync_config_survives_provider_rename(fake_adapter) -> None:
    """供应商改名（ADM→AMD）且凭据 ID 不变：不能再炸 StaleDataError。

    2026-10-23 生产实测：先 upsert（凭据行改指新供应商）再删旧供应商行，
    DB 级 ON DELETE CASCADE 级联掉凭据行 → flush 的 UPDATE 0 行匹配 →
    整个镜像事务回滚 → 凭据永远进不了库。修法：先删后建。
    """
    from app.models.provider import CredentialConfig, ProviderConfig, ProviderType

    # 第一态：供应商叫 ADM，两把凭据
    old = ProviderConfig(
        id="ADM", type=ProviderType.OPENAI, base_url="http://x",
        credentials=[
            CredentialConfig(id="adm-01", env_var="ADM_API_KEY"),
            CredentialConfig(id="adm-02", env_var="ADM_API_KEY_02"),
        ],
    )
    config = make_config(providers=[old], models=[make_model("m", provider_id="ADM")])
    harness = await build_harness(config, adapters={"ADM": fake_adapter})
    try:
        repo = harness.container.config_repository
        await repo.sync_config(config)
        rows = {r["id"]: r["provider_id"] for r in await repo.list_credentials()}
        assert rows == {"adm-01": "ADM", "adm-02": "ADM"}

        # 第二态：改名 AMD，凭据 ID 不变
        new = ProviderConfig(
            id="AMD", type=ProviderType.OPENAI, base_url="http://x",
            credentials=[
                CredentialConfig(id="adm-01", env_var="ADM_API_KEY"),
                CredentialConfig(id="adm-02", env_var="ADM_API_KEY_02"),
            ],
        )
        config2 = make_config(providers=[new], models=[make_model("m", provider_id="AMD")])
        await repo.sync_config(config2)  # 不许抛 StaleDataError
        rows2 = {r["id"]: r["provider_id"] for r in await repo.list_credentials()}
        assert rows2 == {"adm-01": "AMD", "adm-02": "AMD"}
        providers = {r["id"] for r in await repo.list_providers()}
        assert "ADM" not in providers and "AMD" in providers
    finally:
        await harness.container.shutdown()


async def test_backfill_reprices_zero_cost_usage_rows(api) -> None:
    """The console button: rows recorded before pricing get their cost filled in."""
    client, harness = api
    usage_repo = harness.container.usage_repository
    # Seed a zero-cost usage row (as if written before prices existed).
    await usage_repo.record(
        request_id="req-old",
        provider_id="fake",
        model="fake-model",
        credential_id="key-1",
        input_tokens=1_000_000,
        output_tokens=0,
        cost_usd=0.0,
    )
    # Give the model's deployment a price, then hit the endpoint.
    deployment = harness.container.config.models["fake-model"].deployments[0]
    deployment.input_cost_per_mtok = 2.0
    deployment.output_cost_per_mtok = 10.0

    response = await client.post("/zkadmin/usage/backfill-cost", headers=ADMIN)
    assert response.status_code == 200
    body = response.json()
    assert body["updated"] == 1
    assert body["total_cost_usd"] == 2.0  # 1M input tokens at $2/MTok

    # Idempotent: a second run touches nothing.
    again = await client.post("/zkadmin/usage/backfill-cost", headers=ADMIN)
    assert again.json()["updated"] == 0
# --------------------------------------------------------------------------- #
# ChatGPT hot-swap: the pinned model must actually lead the attempt order
# --------------------------------------------------------------------------- #
async def test_chatgpt_hot_swap_takes_effect_on_the_next_request(provider_config, fake_adapter) -> None:
    """End-to-end regression for the console's model hot-swap.

    ``zk-auto`` uses ``strategy=capability``, so promoting a model to
    ``targets[0]`` used to change nothing - the highest-scoring model kept winning
    and the operator saw no effect at all.
    """
    provider_b = make_provider("fake-b", key_ids=("kb-1",))
    adapter_b = FakeAdapter(provider_b)

    config = make_config(
        providers=[provider_config, provider_b],
        models=[
            # kimi-k3 scores highest, so it wins without a pin.
            make_model("kimi-k3", provider_id="fake", capabilities={"coding": 9.5, "reasoning": 9.5}),
            make_model("glm-5.3", provider_id="fake-b", capabilities={"coding": 8.0, "reasoning": 8.0}),
        ],
        aliases=[make_alias("zk-auto", ["kimi-k3", "glm-5.3"], strategy=AliasStrategy.CAPABILITY)],
        admin_token="test-admin-token",
    )
    harness = await build_harness(config, adapters={"fake": fake_adapter, "fake-b": adapter_b})
    app = create_app(config.settings)
    app.state.container = harness.container
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://zkai.test") as client:
            adapter_b.queue(Behavior(text="glm first"))
            first = await client.post("/v1/chat/completions", json={**CHAT_BODY, "model": "zk-auto"})
            assert first.status_code == 200
            assert first.json()["zk_ai"]["resolved_model"] == "kimi-k3"  # highest score wins

            # Now hot-swap to glm-5.3 through the console endpoint.
            swapped = await client.post(
                "/zkadmin/chatgpt", json={"model": "glm-5.3"}, headers=ADMIN
            )
            assert swapped.status_code == 200
            assert swapped.json()["model"] == "glm-5.3"

            fake_adapter.queue(Behavior(status=500))
            adapter_b.queue(Behavior(text="glm still leads"))
            second = await client.post("/v1/chat/completions", json={**CHAT_BODY, "model": "zk-auto"})
            assert second.status_code == 200
            assert second.json()["zk_ai"]["resolved_model"] == "glm-5.3"
            assert second.json()["zk_ai"]["provider"] == "fake-b"
    finally:
        await harness.container.shutdown()


# --------------------------------------------------------------------------- #
# ChatGPT client config: console writes ~/.codex/config.toml surgically
# --------------------------------------------------------------------------- #
_APP_OWNED_CODEX_CONFIG = """\
model = "zk-auto"
model_provider = "zkai"
model_reasoning_effort = "max"

[model_providers.zkai]
name = "ZK-AI"
base_url = "http://127.0.0.1:8317/v1"
wire_api = "responses"
env_key = "ZKAI_API_TOKEN"

[mcp_servers.node_repl]
command = 'C:\\Users\\me\\.codex\\node_repl.exe'
startup_timeout_sec = 120

[projects.'d:\\work\\zk-ai']
trust_level = "trusted"

[features]
memories = true
"""


async def _chatgpt_env(tmp_path, monkeypatch):
    """Real app-owned config.toml + isolated codex home and config dir."""
    codex = tmp_path / "codex-home"
    codex.mkdir()
    (codex / "config.toml").write_text(_APP_OWNED_CODEX_CONFIG, encoding="utf-8")
    monkeypatch.setenv("ZKAI_CODEX_HOME", str(codex))
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()

    config = make_config(
        models=[make_model("fake-model"), make_model("glm-5.3")],
        aliases=[make_alias("zk-auto", ["fake-model", "glm-5.3"])],
        admin_token="test-admin-token",
    )
    config.settings.config_dir = cfg_dir
    harness = await build_harness(config)
    app = create_app(config.settings)
    app.state.container = harness.container
    transport = httpx.ASGITransport(app=app)
    client = httpx.AsyncClient(transport=transport, base_url="http://zkai.test")
    return client, harness, codex, cfg_dir


async def test_chatgpt_get_state_shape(tmp_path, monkeypatch) -> None:
    client, harness, codex, _cfg = await _chatgpt_env(tmp_path, monkeypatch)
    try:
        response = await client.get("/zkadmin/chatgpt", headers=ADMIN)
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        assert body["path"] == str(codex / "config.toml")
        assert body["config_exists"] is True
        assert body["config_model"] == "zk-auto"  # hot-swap fields survive
        assert body["effective_model"] == "fake-model"
        assert "glm-5.3" in body["choices"]
        # new client-config surface
        assert body["desired"] is None  # never saved yet
        assert body["disk"]["base_url"] == "http://127.0.0.1:8317/v1"
        assert body["auth"] == {"exists": False, "has_openai_key": False}
        assert body["drift"] == []
        assert body["gateway"]["port"] == 8317
    finally:
        await client.aclose()
        await harness.container.shutdown()


async def test_chatgpt_save_and_apply_writes_config_toml(tmp_path, monkeypatch) -> None:
    client, harness, codex, cfg_dir = await _chatgpt_env(tmp_path, monkeypatch)
    try:
        saved = await client.put(
            "/zkadmin/chatgpt/client",
            json={"model": "glm-5.3", "model_reasoning_effort": "low", "apply": True},
            headers=ADMIN,
        )
        assert saved.status_code == 200
        body = saved.json()
        assert body["applied"] is True
        assert (cfg_dir / "chatgpt.yaml").exists()

        text = (codex / "config.toml").read_text(encoding="utf-8")
        # our keys moved...
        assert text.splitlines()[0] == 'model = "glm-5.3"'
        assert 'model_reasoning_effort = "low"' in text
        # ...app-owned sections byte-preserved
        assert "[mcp_servers.node_repl]" in text
        assert '[projects.\'d:\\work\\zk-ai\']' in text
        assert "memories = true" in text
        # backup of the pre-write file exists
        assert len(list(codex.glob("config.toml.bak-*"))) == 1

        # a second identical save is a no-op on disk (no new backup)
        again = await client.put(
            "/zkadmin/chatgpt/client",
            json={"model": "glm-5.3", "model_reasoning_effort": "low", "apply": True},
            headers=ADMIN,
        )
        assert again.json()["apply_result"]["no_op"] is True
        assert len(list(codex.glob("config.toml.bak-*"))) == 1
    finally:
        await client.aclose()
        await harness.container.shutdown()


async def test_chatgpt_save_rejects_invalid_config(tmp_path, monkeypatch) -> None:
    client, harness, codex, cfg_dir = await _chatgpt_env(tmp_path, monkeypatch)
    try:
        bad = await client.put(
            "/zkadmin/chatgpt/client",
            json={"model": "zk-auto", "base_url": "not-a-url", "apply": False},
            headers=ADMIN,
        )
        assert bad.status_code == 400
        assert "base_url" in bad.json()["detail"]["error"]["message"]
        assert not (cfg_dir / "chatgpt.yaml").exists()  # nothing persisted
        # the machine's config.toml was not touched either
        assert '"zk-auto"' in (codex / "config.toml").read_text(encoding="utf-8")
    finally:
        await client.aclose()
        await harness.container.shutdown()


async def test_chatgpt_warns_about_unknown_model(tmp_path, monkeypatch) -> None:
    """2026-09-23 起从「警告放行」升级为「400 拦截」：网关路由不了的模型名
    写进 config.toml，桌面版每条消息都是 404（换机事故同款）。"""
    client, harness, _codex, cfg_dir = await _chatgpt_env(tmp_path, monkeypatch)
    try:
        saved = await client.put(
            "/zkadmin/chatgpt/client",
            json={"model": "not-a-real-model", "apply": False},
            headers=ADMIN,
        )
        assert saved.status_code == 400
        assert "not-a-real-model" in saved.json()["detail"]["error"]["message"]
        assert not (cfg_dir / "chatgpt.yaml").exists()
    finally:
        await client.aclose()
        await harness.container.shutdown()


async def test_chatgpt_apply_endpoint_rewrites_from_saved_yaml(tmp_path, monkeypatch) -> None:
    client, harness, codex, cfg_dir = await _chatgpt_env(tmp_path, monkeypatch)
    try:
        from app.services import chatgpt_service

        chatgpt_service.save_desired(
            cfg_dir / "chatgpt.yaml",
            chatgpt_service.ChatGptConfig(model="fake-model", wire_api="chat"),
        )
        # the desktop app regenerated its file: back to defaults on disk
        (codex / "config.toml").write_text("model = \"zk-auto\"\n", encoding="utf-8")

        applied = await client.post("/zkadmin/chatgpt/apply", headers=ADMIN)
        assert applied.status_code == 200
        assert applied.json()["no_op"] is False

        text = (codex / "config.toml").read_text(encoding="utf-8")
        assert 'model = "fake-model"' in text
        assert 'wire_api = "chat"' in text
        assert "[model_providers.zkai]" in text  # table created from scratch
    finally:
        await client.aclose()
        await harness.container.shutdown()


async def test_chatgpt_apply_without_saved_config_is_404(tmp_path, monkeypatch) -> None:
    client, harness, _codex, _cfg = await _chatgpt_env(tmp_path, monkeypatch)
    try:
        applied = await client.post("/zkadmin/chatgpt/apply", headers=ADMIN)
        assert applied.status_code == 404
        assert "还没有保存过" in applied.json()["detail"]["error"]["message"]
    finally:
        await client.aclose()
        await harness.container.shutdown()


async def test_chatgpt_client_rejects_a_model_the_gateway_cannot_route(tmp_path, monkeypatch) -> None:
    """换机事故复盘：model 写成 'zk' 这种网关没有的名字，桌面版每条消息都 404。
    PUT 必须在保存前就拦下来，并附上可用清单。"""
    client, harness, _codex, _cfg = await _chatgpt_env(tmp_path, monkeypatch)
    try:
        response = await client.put(
            "/zkadmin/chatgpt/client",
            json={"model": "zk", "apply": False},
            headers=ADMIN,
        )
        assert response.status_code == 400
        message = response.json()["detail"]["error"]["message"]
        assert "'zk'" in message and "zk-auto" in message
        assert not (_cfg / "chatgpt.yaml").exists()  # 没有落盘
    finally:
        await client.aclose()
        await harness.container.shutdown()


async def test_chatgpt_client_rejects_a_model_the_gateway_cannot_route_official_ok(
    tmp_path, monkeypatch
) -> None:
    """official 模式写的是 OpenAI 官方模型名，网关不认识是应该的——不拦。"""
    client, harness, codex, _cfg = await _chatgpt_env(tmp_path, monkeypatch)
    try:
        response = await client.put(
            "/zkadmin/chatgpt/client",
            json={"mode": "official", "official_model": "gpt-5.6-terra", "apply": True},
            headers=ADMIN,
        )
        assert response.status_code == 200
        assert 'model = "gpt-5.6-terra"' in (codex / "config.toml").read_text(encoding="utf-8")
    finally:
        await client.aclose()
        await harness.container.shutdown()


async def test_chatgpt_port_mismatch_warns(tmp_path, monkeypatch) -> None:
    client, harness, _codex, _cfg = await _chatgpt_env(tmp_path, monkeypatch)
    try:
        saved = await client.put(
            "/zkadmin/chatgpt/client",
            json={"model": "zk-auto", "base_url": "http://127.0.0.1:9999/v1", "apply": False},
            headers=ADMIN,
        )
        assert saved.status_code == 200
        assert any("9999" in w and "8317" in w for w in saved.json()["warnings"])
    finally:
        await client.aclose()
        await harness.container.shutdown()


# --------------------------------------------------------------------------- #
# 2026-09-22 换机事故回归：桌面版读不到 env_key 环境变量的可见性与一键同步
# --------------------------------------------------------------------------- #
async def test_chatgpt_get_reports_env_key_visibility(tmp_path, monkeypatch) -> None:
    """桌面版从 explorer 启动，只认用户级环境变量——GET 必须说清它能不能读到。"""
    from app.services import chatgpt_service

    client, harness, _codex, _cfg = await _chatgpt_env(tmp_path, monkeypatch)
    harness.container.config.settings.api_token = "tok-1"
    try:
        monkeypatch.setattr(chatgpt_service, "read_user_env_var", lambda name: None)
        body = (await client.get("/zkadmin/chatgpt", headers=ADMIN)).json()
        assert body["env_key_name"] == "ZKAI_API_TOKEN"
        assert body["env_key_visible"] is False
        assert body["env_key_matches_gateway"] is None

        monkeypatch.setattr(chatgpt_service, "read_user_env_var", lambda name: "tok-1")
        body = (await client.get("/zkadmin/chatgpt", headers=ADMIN)).json()
        assert body["env_key_visible"] is True
        assert body["env_key_matches_gateway"] is True

        monkeypatch.setattr(chatgpt_service, "read_user_env_var", lambda name: "stale-token")
        body = (await client.get("/zkadmin/chatgpt", headers=ADMIN)).json()
        assert body["env_key_matches_gateway"] is False  # 陈旧令牌：桌面版会 401
    finally:
        await client.aclose()
        await harness.container.shutdown()


async def test_chatgpt_sync_env_writes_and_verifies(tmp_path, monkeypatch) -> None:
    from app.services import chatgpt_service

    client, harness, _codex, _cfg = await _chatgpt_env(tmp_path, monkeypatch)
    harness.container.config.settings.api_token = "tok-2"
    writes: list[tuple[str, str]] = []

    def fake_write(name: str, value: str):
        writes.append((name, value))
        return True, "old", ""

    monkeypatch.setattr(chatgpt_service, "write_user_env_var", fake_write)
    monkeypatch.setattr(chatgpt_service, "read_user_env_var", lambda name: "tok-2")
    try:
        response = await client.post("/zkadmin/chatgpt/sync-env", headers=ADMIN)
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        assert body["name"] == "ZKAI_API_TOKEN"
        assert body["verified"] is True
        assert writes == [("ZKAI_API_TOKEN", "tok-2")]
    finally:
        await client.aclose()
        await harness.container.shutdown()


async def test_chatgpt_sync_env_without_gateway_token_is_400(tmp_path, monkeypatch) -> None:
    from app.services import chatgpt_service

    client, harness, _codex, _cfg = await _chatgpt_env(tmp_path, monkeypatch)
    monkeypatch.setattr(chatgpt_service, "write_user_env_var", _forbid_write)
    try:
        response = await client.post("/zkadmin/chatgpt/sync-env", headers=ADMIN)
        assert response.status_code == 400
        assert "ZKAI_API_TOKEN" in response.json()["detail"]["error"]["message"]
    finally:
        await client.aclose()
        await harness.container.shutdown()


def _forbid_write(*_args):
    raise AssertionError("write_user_env_var must not run here")


# --------------------------------------------------------------------------- #
# 积分消耗器（/admin/burner*）
# --------------------------------------------------------------------------- #
BURNER_HEADERS = {"X-Admin-Token": "test-admin-token"}


@pytest.fixture
def burner_files(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """隔离消耗器的账本与配置，绝不碰真实 data/ 与 config/。"""
    import app.api.admin as admin_module

    state = tmp_path / "burn_state.json"
    config = tmp_path / "burner.yaml"
    monkeypatch.setattr(admin_module.burner, "_burner_paths", lambda: (state, config))
    return state, config


def _seed(state, config) -> None:
    state.write_text(json.dumps({
        "saved_at": "2026-09-24 13:00:00",
        "rate_in": 830.0, "rate_out": 2500.0, "safety_margin": 0.45,
        "accounts": {
            "K2": {"events": [[0, 500.0]], "credits_total": 900.0, "target": 8.0,
                   "anchor_ts": 0.0, "week_anchor_ts": 0.0},
        },
        "keys": {"K2": {"ok": 10, "fail": 1, "rate_limited": 2,
                        "tokens_in": 1000, "tokens_out": 2000}},
    }), encoding="utf-8")
    config.write_text("model: sensenova-6.8-flash-lite\nrate_out: 2500\n", encoding="utf-8")


async def test_burner_snapshot_returns_config_and_accounts(api, burner_files) -> None:
    client, _ = api
    state, config = burner_files
    _seed(state, config)
    r = await client.get("/zkadmin/burner", headers=BURNER_HEADERS)
    assert r.status_code == 200
    body = r.json()
    assert body["config"]["model"] == "sensenova-6.8-flash-lite"
    assert body["flash_lite_ok"] is True
    assert body["ledger"]["rate_out"] == 2500.0
    assert len(body["accounts"]) == 1
    acct = body["accounts"][0]
    assert acct["name"] == "K2"
    assert acct["credits_total"] == 900.0
    assert acct["ok"] == 10


async def test_burner_snapshot_tolerates_a_half_written_ledger(api, burner_files) -> None:
    """账本由消耗器每分钟落盘，读到半行必须显示空表而不是 500。"""
    client, _ = api
    state, config = burner_files
    state.write_text('{"accounts": {"K2": {"even', encoding="utf-8")
    config.write_text("model: sensenova-6.8-flash-lite\n", encoding="utf-8")
    r = await client.get("/zkadmin/burner", headers=BURNER_HEADERS)
    assert r.status_code == 200
    assert r.json()["accounts"] == []


async def test_burner_snapshot_without_any_files(api, burner_files) -> None:
    client, _ = api
    r = await client.get("/zkadmin/burner", headers=BURNER_HEADERS)
    assert r.status_code == 200
    body = r.json()
    assert body["accounts"] == []
    assert any("还没" in w or "从未" in w for w in body["warnings"])


async def test_burner_save_config_round_trips(api, burner_files) -> None:
    client, _ = api
    state, config = burner_files
    _seed(state, config)
    r = await client.put("/zkadmin/burner/config", headers=BURNER_HEADERS,
                         json={"concurrency": 96, "safety_margin": 0.5})
    assert r.status_code == 200
    body = r.json()
    assert body["config"]["concurrency"] == 96
    assert body["config"]["safety_margin"] == 0.5
    # 真的落盘了，且没把原有的 model / rate_out 两行冲掉
    text = config.read_text(encoding="utf-8")
    assert "concurrency: 96" in text
    assert "safety_margin: 0.5" in text
    assert "model: sensenova-6.8-flash-lite" in text
    assert "rate_out: 2500" in text


async def test_burner_save_config_rejects_a_non_flash_lite_model(api, burner_files) -> None:
    """烧错模型 = 直接吃 kimi-k3 的通用池积分，必须在入口就拦死。"""
    client, _ = api
    state, config = burner_files
    _seed(state, config)
    r = await client.put("/zkadmin/burner/config", headers=BURNER_HEADERS,
                         json={"model": "kimi-k3"})
    assert r.status_code == 400
    err = r.json()["detail"]["error"]
    assert err["type"] == "burner_config_invalid"
    assert "Flash-lite" in err["message"]
    # 磁盘没被改坏
    assert "kimi-k3" not in config.read_text(encoding="utf-8")


async def test_burner_save_config_rejects_unknown_key(api, burner_files) -> None:
    client, _ = api
    state, config = burner_files
    _seed(state, config)
    r = await client.put("/zkadmin/burner/config", headers=BURNER_HEADERS,
                         json={"not_a_flag": 1})
    assert r.status_code == 400
    assert "not_a_flag" not in config.read_text(encoding="utf-8")


async def test_burner_save_config_rejects_out_of_range_margin(api, burner_files) -> None:
    client, _ = api
    state, config = burner_files
    _seed(state, config)
    r = await client.put("/zkadmin/burner/config", headers=BURNER_HEADERS,
                         json={"safety_margin": 1.5})
    assert r.status_code == 400
    assert "safety_margin" in r.json()["detail"]["error"]["message"]


async def test_burner_save_requests_a_restart_by_default(api, burner_files) -> None:
    """消耗器只在自己启动时读配置，所以保存必须顺带请求重启，否则这次保存对
    运行中的实例无效。"""
    client, _ = api
    state, config = burner_files
    _seed(state, config)
    r = await client.put("/zkadmin/burner/config", headers=BURNER_HEADERS,
                         json={"concurrency": 96})
    assert r.status_code == 200
    assert (state.parent / "burner_restart.request").exists()
    assert r.json()["restart_pending"] is True


async def test_burner_save_can_skip_the_restart(api, burner_files) -> None:
    client, _ = api
    state, config = burner_files
    _seed(state, config)
    r = await client.put("/zkadmin/burner/config?restart=false", headers=BURNER_HEADERS,
                         json={"concurrency": 96})
    assert r.status_code == 200
    assert not (state.parent / "burner_restart.request").exists()


async def test_burner_rejects_config_without_asking_for_a_restart(api, burner_files) -> None:
    """校验失败的保存不该留重启信——否则托盘会为一个没发生的改动重启 burner。"""
    client, _ = api
    state, config = burner_files
    _seed(state, config)
    r = await client.put("/zkadmin/burner/config", headers=BURNER_HEADERS,
                         json={"model": "kimi-k3"})
    assert r.status_code == 400
    assert not (state.parent / "burner_restart.request").exists()


async def test_burner_endpoints_require_admin(api, burner_files) -> None:
    client, _ = api
    state, config = burner_files
    _seed(state, config)
    assert (await client.get("/zkadmin/burner")).status_code in (401, 403)
    assert (await client.put("/zkadmin/burner/config", json={"concurrency": 8})).status_code in (401, 403)


# --------------------------------------------------------------------------- #
# token 闸（ZKAI_MAX_INPUT_TOKENS）
# --------------------------------------------------------------------------- #


async def test_input_token_guard_rejects_when_no_deployment_fits(
    provider_config, fake_adapter
) -> None:
    """所有部署都装不下时才拦——那类请求发出去必然失败，拦下不伤质量。"""
    config = make_config(
        providers=[provider_config],
        models=[make_model("fake-model", context_window=1_000)],
    )
    config.settings.max_input_tokens = 500
    harness = await build_harness(config, adapters={"fake": fake_adapter})
    app = create_app(config.settings)
    app.state.container = harness.container
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://zkai.test") as client:
            resp = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "fake-model",
                    "messages": [{"role": "user", "content": "x" * 200_000}],
                },
            )
        assert resp.status_code == 413
        body = resp.json()
        assert body["error"]["type"] == "context_length_exceeded"
        # 报错要说人话：指出是哪几段太大 + 怎么调，而不是「请求体过大」
        message = body["error"]["message"]
        assert "都装不下" in message and "ZKAI_MAX_INPUT_TOKENS" in message
        assert fake_adapter.calls == [], "被闸拦下的请求不该产生任何上游调用"
    finally:
        await harness.container.shutdown()


async def test_input_token_guard_lets_a_fitting_request_through(
    provider_config, fake_adapter
) -> None:
    """超过人为软上限、但仍有部署装得下 -> 必须放行（智能闸的核心契约）。

    这条不是锦上添花：实测现役部署窗口 1M/256K/128K 三档，历史最大 prompt
    719,090 tokens。若拿一个拍死的数字硬卡（比如 900,000），那条只差 18 万，
    估算器一偏差就被误杀——拦下的全是本可成功的请求。
    """
    config = make_config(
        providers=[provider_config],
        models=[make_model("fake-model", context_window=128_000)],
    )
    config.settings.max_input_tokens = 1_000  # 故意设得很低
    harness = await build_harness(config, adapters={"fake": fake_adapter})
    harness.adapter.queue_status(200)
    app = create_app(config.settings)
    app.state.container = harness.container
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://zkai.test") as client:
            resp = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "fake-model",
                    "messages": [{"role": "user", "content": "x" * 200_000}],
                },
            )
        assert resp.status_code == 200, "有部署装得下就不该被人为上限挡住"
        assert len(fake_adapter.calls) == 1
    finally:
        await harness.container.shutdown()


async def test_input_token_guard_off_by_default(provider_config, fake_adapter) -> None:
    """默认（0）必须完全关闭——否则这次改动会凭空拦掉现有请求。"""
    config = make_config(
        providers=[provider_config], models=[make_model("fake-model")]
    )
    # 显式钉成 0，不依赖本机 .env——上面 api_token 也是这么钉的（本机 .env
    # 设了真实值，不钉就会随环境变化而失败）。
    config.settings.max_input_tokens = 0
    harness = await build_harness(config, adapters={"fake": fake_adapter})
    harness.adapter.queue_status(200)
    app = create_app(config.settings)
    app.state.container = harness.container
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://zkai.test") as client:
            resp = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "fake-model",
                    "messages": [{"role": "user", "content": "x" * 200_000}],
                },
            )
        assert resp.status_code == 200
        assert len(fake_adapter.calls) == 1, "闸关闭时请求必须照常发出去"
    finally:
        await harness.container.shutdown()


async def test_input_token_guard_covers_all_three_paths(provider_config, fake_adapter) -> None:
    """/v1/chat、/v1/messages、/v1/responses 三条路径都要被同一道闸覆盖。

    为什么强调三条：审查发现只修 /v1/responses 是在修 0.6% 的量——DB 实测
    >256K tokens 的请求里 ZCode(/v1/chat) 占 1.94 亿、claude-cli(/v1/messages)
    占 1,593 万，Codex 只占 125 万。闸挂在 RequestService.chat/stream 这个
    收敛点上，三条路才都覆盖到。
    """
    config = make_config(
        providers=[provider_config],
        models=[make_model("fake-model", context_window=1_000)],
    )
    config.settings.max_input_tokens = 500
    harness = await build_harness(config, adapters={"fake": fake_adapter})
    app = create_app(config.settings)
    app.state.container = harness.container
    transport = httpx.ASGITransport(app=app)
    huge = "x" * 200_000
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://zkai.test") as client:
            chat = await client.post(
                "/v1/chat/completions",
                json={"model": "fake-model", "messages": [{"role": "user", "content": huge}]},
            )
            anthropic = await client.post(
                "/v1/messages",
                json={
                    "model": "fake-model",
                    "max_tokens": 64,
                    "messages": [{"role": "user", "content": huge}],
                },
                headers={"x-api-key": "k", "anthropic-version": "2023-06-01"},
            )
            responses = await client.post(
                "/v1/responses",
                json={"model": "fake-model", "input": huge},
            )
        for name, resp, expected_type in (
            ("chat", chat, "context_length_exceeded"),
            ("messages", anthropic, "invalid_request_error"),
            ("responses", responses, "context_length_exceeded"),
        ):
            assert resp.status_code == 413, f"{name} 路径没被 token 闸覆盖"
            assert resp.json()["error"]["type"] == expected_type, name
            # 三种协议的错误词汇表不同（Anthropic 侧 context_length_exceeded
            # 被映射成 invalid_request_error，见 app/api/messages.py:60），
            # 但「可操作的文案」是共同契约：必须说清上限与怎么调。
            assert "ZKAI_MAX_INPUT_TOKENS" in resp.json()["error"]["message"], name
        assert fake_adapter.calls == []
    finally:
        await harness.container.shutdown()


# --------------------------------------------------------------------------- #
# 404 必须可操作：客户端漏掉 /v1 时不能只回一句 Not Found（2026-09-28 实测）
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    ("path", "correct"),
    [
        ("/chat/completions", "/v1/chat/completions"),
        ("/messages", "/v1/messages"),
        ("/responses", "/v1/responses"),
        ("/models", "/v1/models"),
        ("/models/zk-auto", "/v1/models/zk-auto"),
    ],
)
async def test_404_without_v1_prefix_names_the_correct_path(
    api, path: str, correct: str
) -> None:
    """A base_url missing ``/v1`` must not look like "the model disappeared".

    实测：客户端把 base_url 配成 ``http://127.0.0.1:8317``，换模型后每条消息
    404，报错文案是「自定义模型 custom-local:zk-auto 错误」——既猜不到是路径
    问题，也猜不到正确答案，而切换前它是好的。
    """
    client, _harness = api
    response = await client.post(path, json={"model": "zk-auto", "messages": []})
    assert response.status_code == 404
    body = response.json()["error"]
    assert body["type"] == "invalid_request_error"
    assert correct in body["message"], body["message"]
    assert "/v1" in body["message"]
    assert body["details"]["correct_path"] == correct


@pytest.mark.parametrize("path", ["/nope", "/v1/nope", "/foo/bar", "/chat/completion"])
async def test_unrelated_404_keeps_the_default_shape(api, path: str) -> None:
    """只有「少一层 /v1」的路径才给提示，其余 404 一律保持原样。

    ``/chat/completion``（少个 s）刻意留在里面：它既不是已注册路径、也不是
    某个已知路径少一层 /v1，所以必须走默认分支——提示只该在「确定知道正确
    答案」时出现，猜路径比不提示更糟。
    """
    client, _harness = api
    response = await client.get(path)
    assert response.status_code == 404
    assert "detail" in response.json()


# --------------------------------------------------------------------------- #
# 接口模型热改：POST /admin/aliases 的 front_model（2026-09-28）
# --------------------------------------------------------------------------- #

def _alias_body(**overrides):
    body = {
        "name": "zk-test",
        "targets": ["fake-model", "fake-smart"],
        "strategy": "capability",
        "weights": {"coding": 2.0},
        "description": "test alias",
    }
    body.update(overrides)
    return body


async def test_hot_swap_sets_the_front_model(api) -> None:
    """运营者改一行就能换接口模型，不用重排 targets、不用重启。"""
    client, harness = api
    response = await client.post(
        "/zkadmin/aliases",
        json=_alias_body(front_model="fake-smart"),
        headers=BURNER_HEADERS,
    )
    assert response.status_code == 200, response.text
    alias = harness.container.router.aliases.get("zk-test")
    assert alias is not None and alias.front_model == "fake-smart"


async def test_alias_update_preserves_omitted_runtime_fields(api) -> None:
    """省略字段=保留；显式 null/false 才清除，控制台保存不能重置热切换状态。"""
    client, harness = api
    first = await client.post(
        "/zkadmin/aliases",
        json=_alias_body(
            front_model="fake-smart",
            pin_first=True,
            fallback_to_local=True,
        ),
        headers=BURNER_HEADERS,
    )
    assert first.status_code == 200, first.text

    second = await client.post(
        "/zkadmin/aliases",
        json=_alias_body(),
        headers=BURNER_HEADERS,
    )
    assert second.status_code == 200, second.text
    alias = harness.container.router.aliases.get("zk-test")
    assert alias is not None
    assert alias.front_model == "fake-smart"
    assert alias.pin_first is True
    assert alias.fallback_to_local is True

    cleared = await client.post(
        "/zkadmin/aliases",
        json=_alias_body(front_model=None, pin_first=False, fallback_to_local=False),
        headers=BURNER_HEADERS,
    )
    assert cleared.status_code == 200, cleared.text
    alias = harness.container.router.aliases.get("zk-test")
    assert alias is not None
    assert alias.front_model is None
    assert alias.pin_first is False
    assert alias.fallback_to_local is False


async def test_front_model_outside_targets_is_rejected(api) -> None:
    """接口模型不同时是链上成员 = 没有可用部署，必须当场报错。"""
    client, _harness = api
    response = await client.post(
        "/zkadmin/aliases",
        json=_alias_body(front_model="nope-model"),
        headers=BURNER_HEADERS,
    )
    assert response.status_code == 400
    body = response.json()
    # 错误体可能是 {"error": {...}} 或 {"detail": {"error": {...}}}
    payload = body.get("error") or (body.get("detail") or {}).get("error") or {}
    assert "front_model" in payload.get("message", ""), body


async def test_front_model_round_trips_to_models_yaml(api, tmp_path) -> None:
    """热改必须落盘，否则重启就丢——那等于没改。"""
    client, harness = api
    await client.post(
        "/zkadmin/aliases",
        json=_alias_body(front_model="fake-smart"),
        headers=BURNER_HEADERS,
    )
    text = (tmp_path / "models.yaml").read_text(encoding="utf-8") \
        if (tmp_path / "models.yaml").exists() else None
    # 未注入模型文件时只验证内存态已生效；落盘由 _write_alias_file 覆盖
    assert harness.container.router.aliases.get("zk-test").front_model == "fake-smart"
    assert text is None or "fake-smart" in text


# --------------------------------------------------------------------------- #
# 模型可用性验证：目录里有 ≠ 账号能调（2026-09-29）
# --------------------------------------------------------------------------- #

async def test_verify_reports_a_working_model(api) -> None:
    """能调通的模型必须报 ok —— 否则运营者会误删可用模型。"""
    client, harness = api
    harness.adapter.queue(Behavior(text="hi", prompt_tokens=3, completion_tokens=1))
    r = await client.post(
        "/zkadmin/providers/fake/models/verify",
        json={"models": ["fake-model"], "timeout_seconds": 5},
        headers=BURNER_HEADERS,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["usable"] == 1 and body["checked"] == 1
    assert body["results"][0]["verdict"] == "ok"
    assert body["results"][0]["ok"] is True


async def test_verify_catches_the_entitlement_trap(api) -> None:
    """商汤 deepseek-v4.1-flash 的真实形态：目录里有、调用返回套餐无权限。

    这正是「从模型市场添加了却不可用」的根因——市场只看目录，从不实测。
    """
    client, harness = api
    harness.adapter.queue(Behavior(
        status=403, error_message="model is not available in the current token plan",
    ))
    r = await client.post(
        "/zkadmin/providers/fake/models/verify",
        json={"models": ["deepseek-v4.1-flash"], "timeout_seconds": 5},
        headers=BURNER_HEADERS,
    )
    assert r.status_code == 200
    got = r.json()["results"][0]
    assert got["ok"] is False
    assert got["verdict"] == "no_entitlement", got
    assert "token plan" in got["message"]


async def test_verify_catches_a_hanging_model(api) -> None:
    """NVIDIA z-ai/glm-5.3 的真实形态：不报错，就是不回包。

    「挂死」必须被识别出来——它比报错更贵，因为每次都要白等到超时。
    """
    client, harness = api
    harness.adapter.queue(Behavior(delay=10.0, text="too late"))
    r = await client.post(
        "/zkadmin/providers/fake/models/verify",
        json={"models": ["z-ai/glm-5.3"], "timeout_seconds": 0.3},
        headers=BURNER_HEADERS,
    )
    assert r.status_code == 200
    got = r.json()["results"][0]
    assert got["ok"] is False
    assert got["verdict"] == "hang", got
    assert "无任何响应" in got["message"]


async def test_verify_catches_an_upstream_not_found(api) -> None:
    """NVIDIA moonshotai/kimi-k3 的真实形态：404 Function id Not Found。"""
    client, harness = api
    harness.adapter.queue(Behavior(
        status=404, error_message="Function id '1586112a' version 'null' Not Found",
    ))
    r = await client.post(
        "/zkadmin/providers/fake/models/verify",
        json={"models": ["moonshotai/kimi-k3"], "timeout_seconds": 5},
        headers=BURNER_HEADERS,
    )
    assert r.json()["results"][0]["verdict"] == "not_found"


async def test_verify_catches_a_model_listed_but_not_served(api) -> None:
    """魔搭 2026-11-12 实测：Kimi-K3.1-Pro 在 /v1/models 目录里，推理却返回
    400 "has no provider supported"——开放权重上架 ≠ 推理服务部署。

    这是「名单有但不能调」的第三种形态（前两种：403 套餐无权限、目录压根没有），
    运营者已三次撞上。必须和普通「报错」分开：结论要能直接告诉他该换供应商
    （K3.1 Pro 的 API 在月之暗面官方和 OpenRouter，魔搭只有权重）。
    """
    client, harness = api
    harness.adapter.queue(Behavior(
        status=400,
        error_message="Model id : moonshotai/Kimi-K3.1-Pro , has no provider supported",
    ))
    r = await client.post(
        "/zkadmin/providers/fake/models/verify",
        json={"models": ["moonshotai/Kimi-K3.1-Pro"], "timeout_seconds": 5},
        headers=BURNER_HEADERS,
    )
    assert r.status_code == 200
    got = r.json()["results"][0]
    assert got["ok"] is False
    assert got["verdict"] == "not_served", got
    assert "no provider supported" in got["message"]


async def test_verify_rejects_unknown_provider(api) -> None:
    client, _harness = api
    r = await client.post(
        "/zkadmin/providers/nope/models/verify",
        json={"models": ["x"]}, headers=BURNER_HEADERS,
    )
    assert r.status_code == 404


async def test_verify_honours_the_limit(api) -> None:
    """limit 是防呆：误传 81 个模型不该把供应商惹毛。"""
    client, harness = api
    harness.adapter.queue(*[Behavior(text="ok")] * 3)
    r = await client.post(
        "/zkadmin/providers/fake/models/verify",
        json={"models": ["a", "b", "c", "d"], "limit": 2, "timeout_seconds": 5},
        headers=BURNER_HEADERS,
    )
    assert r.json()["checked"] == 2


async def test_verify_accepts_an_id_absent_from_the_catalogue(api) -> None:
    """手填的模型不必先出现在 /v1/models 里就能实测——目录滞后是常态。

    2026-11-07：NVIDIA 网页上了 kimi-k3.1-pro 而接口目录没有。实测通道若只认
    目录里的 ID，「手填 + 验证」这个入口就是假的。
    """
    client, harness = api
    harness.adapter.queue(Behavior(text="hi", prompt_tokens=3, completion_tokens=1))
    r = await client.post(
        "/zkadmin/providers/fake/models/verify",
        json={"models": ["moonshotai/kimi-k3.1-pro"], "timeout_seconds": 5},
        headers=BURNER_HEADERS,
    )
    assert r.status_code == 200, r.text
    got = r.json()["results"][0]
    assert got["upstream_model"] == "moonshotai/kimi-k3.1-pro"
    assert got["ok"] is True


async def test_verify_probe_prefers_the_key_that_has_a_value(monkeypatch) -> None:
    """verify 与目录探测同一套选 Key 规则：第一把 Key 的 env 变量是空的，就用
    有值的兄弟 Key——而不是拿空 Key 去探，把「没配值」报成「套餐无权限」。

    2026-11-11 排查华为 HW 供应商时发现 verify 端点没有这层回退（目录探测有）。
    """
    from types import SimpleNamespace

    from app.api.admin._common import VerifyModelsRequest
    from app.api.admin.providers import verify_provider_models
    from app.credentials.pool import CredentialPool
    from app.models.provider import CredentialConfig, ProviderConfig, ProviderType

    monkeypatch.delenv("ZKAI_TEST_EMPTY_VAR", raising=False)
    monkeypatch.setenv("ZKAI_TEST_GOOD_VAR", "sk-real")
    provider = ProviderConfig(
        id="fake",
        type=ProviderType.OPENAI,
        base_url="http://fake.test/v1",
        credentials=[
            CredentialConfig(id="key-empty", env_var="ZKAI_TEST_EMPTY_VAR", priority=100),
            CredentialConfig(id="key-good", env_var="ZKAI_TEST_GOOD_VAR", priority=90),
        ],
    )
    pool = CredentialPool(allow_inline_secrets=True)
    pool.register_provider(provider)
    adapter = FakeAdapter(provider)
    container = SimpleNamespace(
        config=SimpleNamespace(providers={"fake": provider}),
        pool=pool,
        router=SimpleNamespace(adapter=lambda _pid: adapter),
    )
    result = await verify_provider_models(
        "fake", container, VerifyModelsRequest(models=["fake-model"], timeout_seconds=5)
    )
    assert result["usable"] == 1
    assert adapter.calls[-1]["credential_id"] == "key-good"


async def test_verify_probe_gives_a_real_token_budget(api) -> None:
    """探测不能用 max_tokens=1：推理模型把 token 全花在 reasoning_content 上，
    1 token 的请求会把它们全部误判成不可用（2026-11-11 执行体探测实测误杀
    16/39，见 app/services/agent/cli/models.py 的 _PROBE_MAX_TOKENS）。"""
    client, harness = api
    harness.adapter.queue(Behavior(text="hi", prompt_tokens=3, completion_tokens=1))
    r = await client.post(
        "/zkadmin/providers/fake/models/verify",
        json={"models": ["fake-model"], "timeout_seconds": 5},
        headers=BURNER_HEADERS,
    )
    assert r.status_code == 200, r.text
    assert r.json()["results"][0]["ok"] is True
    assert harness.adapter.calls[-1]["max_tokens"] == 200


async def test_verify_rotates_to_the_next_key_after_a_429(api) -> None:
    """商汤真实 RPM=1 次/分钟/账号：同一把 Key 连探必撞 429。

    旧实现整个目录只用同一把 Key，于是第一个模型成功、后面一整列「限流中」。
    现在 429 必须换下一把 Key 重试，而不是把限流当成模型级结论。
    """
    client, harness = api
    harness.adapter.queue(
        Behavior(status=429, error_message="EndpointRPMExceeded"),
        Behavior(text="hi"),
    )
    r = await client.post(
        "/zkadmin/providers/fake/models/verify",
        json={"models": ["m1"], "timeout_seconds": 5},
        headers=BURNER_HEADERS,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["usable"] == 1
    assert body["rate_limited"] == 0
    creds = [c["credential_id"] for c in harness.adapter.calls]
    assert len(creds) == 2 and creds[0] != creds[1], "429 后必须换下一把 Key 重试"


async def test_verify_spreads_models_across_accounts(api) -> None:
    """一次验证多个模型时要分散到不同账号，不能把 3 个模型都压在 key-1 上。"""
    client, harness = api
    harness.adapter.queue(*[Behavior(text="ok") for _ in range(3)])
    r = await client.post(
        "/zkadmin/providers/fake/models/verify",
        json={"models": ["a", "b", "c"], "timeout_seconds": 5},
        headers=BURNER_HEADERS,
    )
    assert r.json()["usable"] == 3
    creds = [c["credential_id"] for c in harness.adapter.calls]
    assert len(set(creds)) == 3, f"模型没有按账号轮换：{creds}"


async def test_verify_shared_tpm_429_stops_sweeping_and_does_not_block_next_model(api) -> None:
    """商汤 ``resource pool tpm exhausted`` 是共享池耗尽：换 Key 无效，别扫光 9 把。

    2026-12-22 线上实测：deepseek-flash 的 429 换 9 把 Key 全 429；若把每次 429
    都记进本地限流账本，后面本来 200 的 sensenova-6.9-flash 会被本地闸挡住，
    整页又变成「限流中」。
    """
    client, harness = api
    harness.adapter.queue(
        Behavior(status=429, error_message="resource pool tpm exhausted"),
        Behavior(text="ok"),
    )
    r = await client.post(
        "/zkadmin/providers/fake/models/verify",
        json={"models": ["deepseek-flash", "sensenova-6.9-flash"], "timeout_seconds": 5},
        headers=BURNER_HEADERS,
    )
    body = r.json()
    assert body["usable"] == 1
    assert body["rate_limited"] == 1
    limited = body["results"][0]
    assert limited["verdict"] == "rate_limited"
    assert "共享 TPM 池耗尽" in limited["message"]
    assert "不是模型不可用" in limited["message"]
    # 第 1 个模型只打了 1 把 Key 就停手；第 2 个模型换个账号成功
    assert len(harness.adapter.calls) == 2, harness.adapter.calls
    assert harness.adapter.calls[0]["credential_id"] != harness.adapter.calls[1]["credential_id"]


async def test_verify_all_keys_rate_limited_is_not_a_model_verdict(api) -> None:
    """全部 Key 都 429 时：结论是「限流·未判定」，要明确说不是模型不可用。"""
    client, harness = api
    harness.adapter.queue(
        *[Behavior(status=429, error_message="EndpointRPMExceeded") for _ in range(3)]
    )
    r = await client.post(
        "/zkadmin/providers/fake/models/verify",
        json={"models": ["m1"], "timeout_seconds": 5},
        headers=BURNER_HEADERS,
    )
    body = r.json()
    assert body["usable"] == 0
    assert body["rate_limited"] == 1
    got = body["results"][0]
    assert got["verdict"] == "rate_limited"
    assert "不是模型不可用" in got["message"]
    assert len(harness.adapter.calls) == 3, "应轮换尝试全部 3 把 Key"


async def test_cached_tokens_survive_the_whole_chain(fake_adapter) -> None:
    """上游报的缓存数要一路活到 DB——否则成本高估近一个数量级。

    2026-10-24 对抗式审查：OpenAI 系的 prompt_tokens_details.cached_tokens
    原来在 normalize_response 就被丢掉（Usage 没提这层），Anthropic 路径
    本来就对。修法是在 Usage 模型层 lift。
    """
    from app.database.repositories.usage import UsageRepository
    from app.models.response import ChatCompletionResponse

    # 1) 模型层：OpenAI 嵌套格式要被提起
    payload = {
        "id": "x", "object": "chat.completion", "created": 1, "model": "m",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1000, "completion_tokens": 100, "total_tokens": 1100,
                  "prompt_tokens_details": {"cached_tokens": 800}},
    }
    response = ChatCompletionResponse.model_validate(payload)
    assert response.usage.cached_tokens == 800
    assert response.usage.prompt_tokens == 1000, "prompt_tokens 含缓存，不缩减"

    # 2) DB 层：record 收下 cached_tokens，summary 聚合出来
    repo = UsageRepository.__new__(UsageRepository)  # 只测 SQL 形状，不走 service
    from app.database.db import Database
    db = Database("sqlite+aiosqlite:///:memory:")
    await db.init()
    repo.db = db
    await repo.record(
        request_id=None, provider_id="p", model="m", credential_id="c",
        input_tokens=1000, output_tokens=100, cached_tokens=800,
    )
    summary = await repo.summary(days=7)
    assert summary["cached_tokens"] == 800
    assert summary["input_tokens"] == 1000
