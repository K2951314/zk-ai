"""流式首包超时（first_byte_timeout，2026-12-23）。

背景：AMD 冷 prefill 静默 50-70s、长尾 150s+，它是 ds/fast 链的最后
一条腿——旧行为只能干等读超时（300s）或墙钟切片。首包超时给它一个
上限：超时换腿；若已是末腿，把前面的腿重排一轮（等了这么久，前面
腿的限流窗口可能已经翻转）。不冷却、不隔离、不原地重试（重 prefill
只会更慢）。
"""

from __future__ import annotations

from app.models.provider import AliasStrategy
from tests.conftest import (
    Behavior,
    FakeAdapter,
    build_harness,
    make_alias,
    make_config,
    make_model,
    make_provider,
)


async def _harness(*, targets: list[str]):
    slow = make_provider("slow", key_ids=("slow-1",))
    slow.first_byte_timeout = 0.05
    fast = make_provider("fast", key_ids=("fast-1", "fast-2", "fast-3"))
    config = make_config(
        providers=[slow, fast],
        models=[
            make_model("slow-model", provider_id="slow"),
            make_model("fast-model", provider_id="fast"),
        ],
        aliases=[make_alias("chain", targets, strategy=AliasStrategy.PRIORITY)],
    )
    adapters = {"slow": FakeAdapter(slow), "fast": FakeAdapter(fast)}
    return await build_harness(config, adapters=adapters)


async def test_first_byte_timeout_fails_over_to_next_leg() -> None:
    harness = await _harness(targets=["slow-model", "fast-model"])
    harness.adapters["slow"].queue(Behavior(first_delay=5, text="too late"))
    harness.adapters["fast"].queue(Behavior(chunks=1, text="fast ok"))

    events = await harness.collect_stream("chain")

    assert any(event.type == "end" for event in events)
    assert len(harness.adapters["slow"].calls) == 1  # 不原地重试
    assert len(harness.adapters["fast"].calls) == 1


async def test_last_leg_first_byte_timeout_requeues_earlier_legs() -> None:
    harness = await _harness(targets=["fast-model", "slow-model"])
    # 第一轮 fast 限流（3 把 Key 都 429）、slow 首包超时；
    # 重排后 fast 窗口已翻转，第二轮成功。
    harness.adapters["fast"].queue(
        Behavior(status=429),
        Behavior(status=429),
        Behavior(status=429),
        Behavior(chunks=1, text="second pass ok"),
    )
    harness.adapters["slow"].queue(Behavior(first_delay=5, text="too late"))
    # 线上首包超时要等 120s，足够前面腿的 60s 限流冷却翻转；测试里把
    # 「时间流逝」模拟成 slow 被调用时清掉 fast 的冷却。
    original_stream = harness.adapters["slow"].stream

    def slow_stream(request, ctx):
        harness.pool.invalidate_cooldowns("fast")
        return original_stream(request, ctx)

    harness.adapters["slow"].stream = slow_stream  # type: ignore[method-assign]

    events = await harness.collect_stream("chain")

    assert any(event.type == "end" for event in events)
    assert len(harness.adapters["slow"].calls) == 1
    assert len(harness.adapters["fast"].calls) == 4


async def test_no_first_byte_timeout_by_default() -> None:
    harness = await _harness(targets=["fast-model"])
    harness.adapters["fast"].queue(Behavior(first_delay=0.2, chunks=1, text="ok"))

    events = await harness.collect_stream("chain")

    assert any(event.type == "end" for event in events)
