"""独立页共享外壳与页面路由的钉子（事件流页）。"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app

_WEB = Path(__file__).resolve().parent.parent / "app" / "web"


def _client() -> TestClient:
    return TestClient(create_app(Settings(environment="test")))


def test_common_js_is_served() -> None:
    with _client() as client:
        r = client.get("/ui/common.js")
    assert r.status_code == 200
    assert "javascript" in r.headers["content-type"]
    assert "var ZKUI" in r.text, "共享外壳的全局名变了，事件流页会 ReferenceError"
    assert "promptLogin" in r.text


def test_independent_pages_share_the_common_shell() -> None:
    for page in ("events.html",):
        html = (_WEB / page).read_text(encoding="utf-8")
        assert '/ui/common.js' in html, f"{page} 没有接入共享外壳（登录兜底缺失）"


def test_common_js_only_keeps_token_in_localstorage() -> None:
    """令牌只存 localStorage，**不许残留**在 URL / 页面 HTML 里。

    2026-11-11 修正断言方式：原来直接禁掉 ``location.search``，把
    「读一次 ?token= 然后立刻 replaceState 抹掉」这个**正确做法**也拦了。
    意图是「令牌不留在地址栏/历史/反代日志里」，不是「不许出现 location.search」。

    现在要求：①只写 localStorage；②如果从 URL 读，必须紧接着 replaceState
    抹掉——只读不抹等于把令牌留在历史里，那才是这条要防的事。
    """
    js = (_WEB / "common.js").read_text(encoding="utf-8")
    assert "localStorage.setItem" in js
    if "location.search" in js:
        assert "history.replaceState" in js, (
            "从 URL 读了令牌就必须立刻 replaceState 抹掉，否则令牌留在浏览器历史里"
        )
        assert 'params.delete("token")' in js, "要从 query 里删掉 token 再替换 URL"





def test_pages_stay_same_origin_only() -> None:
    """前端不许引外部资源（密钥红线之外的第二条同源纪律）。"""
    for page in ("events.html",):
        html = (_WEB / page).read_text(encoding="utf-8")
        for needle in ('src="http', 'href="http', 'src="//', 'href="//'):
            assert needle not in html, f"{page} 引了外部资源：{needle}"


def test_common_shell_exports_the_shared_infrastructure() -> None:
    """共享外壳必须真的导出渲染/反馈基础设施，而不只是令牌。

    2026-11-08 的 M1 只抽了「令牌 + 401 + 登录框」，`esc` 仍有 5 份、
    `api` 包装 3 份、时间格式化 4 份、反馈机制 4 种。2026-11-10 补齐：
    这些成员必须存在，否则独立页会各自长回一份。
    """
    js = (_WEB / "common.js").read_text(encoding="utf-8")
    for member in ("esc", "toast", "fmtTime", "fmtEpoch", "dur", "theme",
                   "token", "setToken", "api", "authError", "promptLogin"):
        assert f"{member}: {member}" in js, f"共享外壳没有导出 {member}"


def test_independent_pages_use_the_shared_esc_and_toast() -> None:
    """页面不许再定义自己的 esc / 时间格式化 / 反馈。

    允许页面保留**领域专用**的格式化（例如 events 的短时间），
    但通用的 HTML 转义必须走 ZKUI.esc —— 多份实现各写各的
    转义规则是 XSS 面，也是"改一处漏四处"的根源。
    """
    for page in ("events.html",):
        html = (_WEB / page).read_text(encoding="utf-8")
        assert "ZKUI.esc" in html, f"{page} 还在用自己那份 esc，应改为 ZKUI.esc"
        # 自己再定义一份 function esc( 就说明没切干净
        assert "function esc(" not in html, f"{page} 仍定义了本地 esc()"





def test_iframe_pages_inherit_the_console_theme() -> None:
    """iframe 里的页要能跟随控制台的主题，不能只看系统偏好。

    控制台用 `documentElement.dataset.theme` 切主题；iframe 子文档拿不到父文档
    的这个属性，而 events.html 原来只靠 `prefers-color-scheme` ——
    父文档暗、系统亮时，整个 iframe 亮着。共享外壳的 `theme()` 负责三级回落
    （父文档 → localStorage → 系统偏好）。
    """
    common = (_WEB / "common.js").read_text(encoding="utf-8")
    assert "window.parent" in common, "theme() 得先尝试读父文档的 data-theme"
    assert "prefers-color-scheme" in common, "最后一级要回落系统偏好"
