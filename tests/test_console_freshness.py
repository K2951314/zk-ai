"""控制台页面禁用缓存 + 桌面模型目录缓存只读守门。"""
from __future__ import annotations

import time
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.api.ui import router as ui_router
from app.models import desktop_catalog as model_discovery


def _client() -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(ui_router)
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


# --------------------------------------------------------------------------- #
# 1. 页面禁用缓存
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    ["/ui", "/ui/events", "/ui/console.css", "/ui/console.js", "/ui/common.js"],
)
async def test_console_pages_disable_caching(path: str) -> None:
    """每个页面/脚本都带 no-store，刷新就一定拿到磁盘上的最新版本。"""
    async with _client() as client:
        resp = await client.get(path)
    assert resp.status_code == 200
    assert "no-store" in resp.headers.get("cache-control", ""), path


@pytest.mark.asyncio
async def test_console_asset_routing_is_explicit() -> None:
    """白名单只放该放的资源：未知路径 404，唯一 token 源 200 且禁缓存。

    ``tokens.css`` 是各页面 @import 的公共样式，一旦漏进白名单，
    整站会静默退回浏览器默认样式——页面能开，但色板全丢。
    """
    async with _client() as client:
        resp = await client.get("/ui/not-a-real-asset")
        tokens = await client.get("/ui/tokens.css")
    assert resp.status_code == 404
    assert tokens.status_code == 200
    assert "--accent-solid" in tokens.text
    assert "no-store" in tokens.headers.get("cache-control", "")


# --------------------------------------------------------------------------- #
# 2. 模型缓存：只读、会过期
# --------------------------------------------------------------------------- #


def test_cached_models_cold_returns_empty(monkeypatch: Any) -> None:
    """缓存冷时返回空，且绝不调用会起子进程的 discover_models。"""
    model_discovery.clear_cache()
    called: list[str] = []

    def _forbid(*args: Any, **kwargs: Any) -> list[str]:
        called.append("discover")
        return []

    monkeypatch.setattr(model_discovery, "discover_models", _forbid)
    assert model_discovery.cached_models("qoder", "qodercli") == []
    assert called == []


def test_cached_models_returns_live_list_without_subprocess() -> None:
    """预热后命中，返回副本（调用方改它不会污染缓存）。"""
    model_discovery.clear_cache()
    model_discovery._CACHE["qoder:qodercli"] = (time.time(), ["Sonus", "ds"])
    got = model_discovery.cached_models("qoder", "qodercli")
    assert got == ["Sonus", "ds"]
    got.append("mutated")
    assert model_discovery.cached_models("qoder", "qodercli") == ["Sonus", "ds"]
    model_discovery.clear_cache()


def test_cached_models_expired_returns_empty() -> None:
    """过了 TTL 就当冷缓存，不能拿旧清单冒充实时。"""
    model_discovery.clear_cache()
    model_discovery._CACHE["qoder:qodercli"] = (
        time.time() - model_discovery._TTL - 1,
        ["old-model"],
    )
    assert model_discovery.cached_models("qoder", "qodercli") == []
    model_discovery.clear_cache()

