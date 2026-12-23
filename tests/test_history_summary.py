"""裁剪摘要升级：被删段换成快模型摘要，失败退回占位句。

守的契约：
* 摘要成功 → 占位句被结构化摘要替代，且裁完仍装进预算；
* 摘要失败 / 超时 / 空 → 占位句原样保留，主请求不受影响；
* 同段历史命中缓存 → 不重复调用摘要模型，摘要逐字一致（前缀稳定）；
* 未配置摘要模型 → 行为与升级前完全一致（零内部调用）；
* tool 配对不变量在摘要路径下同样成立。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from app.models.request import ChatCompletionRequest, ChatMessage
from app.models.response import ChatCompletionResponse
from app.services.request_service import RequestService
from tests.test_history import _assert_valid_shape, _conversation

SUMMARY = "## 已改文件与关键改动\n改了 app/x.py\n## 未决事项与下一步\n无"


class _FakeScheduler:
    """只实现摘要路径用到的 execute；可编程成功/失败/挂起。"""

    def __init__(self, *, mode: str = "ok") -> None:
        self.mode = mode
        self.calls: list[ChatCompletionRequest] = []
        self.max_input_tokens = 0

    async def execute(self, request: ChatCompletionRequest, *, request_id: str) -> Any:
        self.calls.append(request)
        if self.mode == "fail":
            raise RuntimeError("上游 429")
        if self.mode == "hang":
            await asyncio.sleep(60)
        content = SUMMARY if self.mode == "ok" else "   "
        response = ChatCompletionResponse.model_validate(
            {
                "id": "x",
                "object": "chat.completion",
                "created": 0,
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": content},
                        "finish_reason": "stop",
                    }
                ],
            }
        )
        return SimpleNamespace(response=response)


def _service(scheduler: _FakeScheduler, **kwargs: Any) -> RequestService:
    return RequestService(
        scheduler=scheduler,  # type: ignore[arg-type]
        trim_history_tokens=4_000,
        **kwargs,
    )


def _request(*, tools: bool = False) -> ChatCompletionRequest:
    return ChatCompletionRequest(
        model="ds", messages=_conversation(turns=40, tools=tools)
    )


def _placeholder(request: ChatCompletionRequest) -> ChatMessage:
    found = [
        m
        for m in request.messages
        if isinstance(m.content, str) and m.content.startswith("[ZK-AI]")
    ]
    assert len(found) == 1
    return found[0]


async def test_summary_replaces_placeholder_and_stays_in_budget() -> None:
    scheduler = _FakeScheduler()
    service = _service(scheduler, trim_summary_model="fast")
    request = _request()
    await service._budget_history(request, request_id="r1")
    placeholder = _placeholder(request)
    assert "自动摘要" in placeholder.content
    assert SUMMARY in placeholder.content
    assert request.estimated_input_tokens() <= 4_000
    _assert_valid_shape(request.messages)
    # 内部请求形状：摘要别名、非流式、带结构化要求
    assert len(scheduler.calls) == 1
    internal = scheduler.calls[0]
    assert internal.model == "fast"
    assert internal.stream is False
    assert "已改文件" in internal.messages[0].text()


async def test_summary_failure_falls_back_to_placeholder() -> None:
    service = _service(_FakeScheduler(mode="fail"), trim_summary_model="fast")
    request = _request()
    await service._budget_history(request, request_id="r1")
    placeholder = _placeholder(request)
    assert "已省略" in placeholder.content
    assert SUMMARY not in placeholder.content
    _assert_valid_shape(request.messages)


async def test_summary_timeout_falls_back_to_placeholder() -> None:
    service = _service(
        _FakeScheduler(mode="hang"), trim_summary_model="fast", trim_summary_timeout=0.05
    )
    request = _request()
    await service._budget_history(request, request_id="r1")
    assert "已省略" in _placeholder(request).content


async def test_empty_summary_falls_back_to_placeholder() -> None:
    service = _service(_FakeScheduler(mode="empty"), trim_summary_model="fast")
    request = _request()
    await service._budget_history(request, request_id="r1")
    assert "已省略" in _placeholder(request).content


async def test_same_segment_hits_cache_without_second_call() -> None:
    scheduler = _FakeScheduler()
    service = _service(scheduler, trim_summary_model="fast")
    first, second = _request(), _request()
    await service._budget_history(first, request_id="r1")
    await service._budget_history(second, request_id="r2")
    assert len(scheduler.calls) == 1
    assert _placeholder(first).content == _placeholder(second).content


async def test_no_summary_model_means_no_internal_call() -> None:
    scheduler = _FakeScheduler()
    service = _service(scheduler)  # 未配置摘要模型 = 升级前行为
    request = _request()
    await service._budget_history(request, request_id="r1")
    assert scheduler.calls == []
    assert "已省略" in _placeholder(request).content


async def test_tool_pairing_invariant_holds_with_summary() -> None:
    service = _service(_FakeScheduler(), trim_summary_model="fast")
    request = _request(tools=True)
    await service._budget_history(request, request_id="r1")
    assert SUMMARY in _placeholder(request).content
    _assert_valid_shape(request.messages)
