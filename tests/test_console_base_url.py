"""客户端接入面板 base_url 推导兜底与入口漂移告警的回归守卫。

背景（2026-11-16 换服务器实战，211→115.159.87.18）：``.env`` 不受 git 跟踪、
迁移时整份拷贝，``ZKAI_PUBLIC_BASE_URL`` 把旧 IP 带到新机，面板静默把旧地址
抄给客户端（docs/服务器同步.md §1）。服务端自动探测不可行——网关在反代后面
只听得到回环，看不到公网 IP / https / 路径前缀（settings.py 的 public_base_url
注释写明了这条设计约束）。

2026-12-15 的修法（都在 console.js）：
1. ``cgPublicUrl()``：显式配置仍优先（服务端真相源不被前端静默覆盖）；
   仅当「配置缺失回落回环/通配地址 + 运营者从非回环地址访问」时，按浏览器
   地址栏推导入口（location.origin + /ui 段前缀 + /v1）。
2. ``cgFill()`` 的 ``#cg-url-warn``：配置主机与当前访问主机不一致时红色
   告警；走推导兜底时灰色说明。告警只说话、不改值。

前端是 vanilla JS、测试全 Mock 离线（不依赖 node），沿用 test_console_zh.py
的守卫写法把判定逻辑逐行钉住：改任何一个分支都会红。行为本身已用一次性
node 脚本对真实源码验证过 23 例（推导 12 + 告警 11）。
"""

from __future__ import annotations

from app.core.config import PROJECT_ROOT

_JS = (PROJECT_ROOT / "app" / "web" / "console.js").read_text(encoding="utf-8")


def _warn_block() -> str:
    """cgFill 里填充 #cg-url-warn 的那一段（到公网令牌行为止）。"""
    start = _JS.index('const urlWarn = $("#cg-url-warn");')
    end = _JS.index('$("#cg-pub-token")', start)
    return _JS[start:end]


# --------------------------------------------------------------------------- #
# 1. cgPublicUrl：显式配置优先，推导只做兜底
# --------------------------------------------------------------------------- #


def test_public_url_prefers_explicit_config() -> None:
    """显式配置是服务端真相源（/health、base_url 校验共用），前端不得静默覆盖。

    可用地址（非回环/非通配）无条件直接返回——SSH 隧道开控制台时
    location 是回环，也绝不能把显式配置的公网入口换掉。
    """
    assert "if (configured && !cgIsUnusableHost(cfgHost)) return configured;" in _JS


def test_public_url_derives_from_browser_only_after_the_config_branch() -> None:
    """推导分支必须排在显式配置分支之后，且只为非回环访问服务。"""
    config_line = "if (configured && !cgIsUnusableHost(cfgHost)) return configured;"
    derive_line = 'if (!cgIsLoopback(here)) return cgBrowserBase() + "/v1";'
    assert derive_line in _JS
    assert _JS.index(config_line) < _JS.index(derive_line)


def test_local_fallback_keeps_the_gateway_port() -> None:
    """本机访问：回环配置原样保留；通配/空配置给回环 + 网关端口。

    0.0.0.0 绝不能原样抄出去——它是绑定通配符，不是客户端入口。
    """
    assert "if (configured && cgIsLoopback(cfgHost)) return configured;" in _JS
    assert 'return "http://127.0.0.1:" + port + "/v1";' in _JS


def test_unusable_host_covers_loopback_and_wildcard_bind() -> None:
    """0.0.0.0 / :: 是「听所有网卡」的通配绑定，不是客户端入口。

    本机零配置（ZKAI_HOST=0.0.0.0、未配公网入口）的回落值正是它，
    必须与回环同等对待：远程访问走推导，本机访问给 127.0.0.1。
    """
    assert (
        'return cgIsLoopback(h) || h === "0.0.0.0" || h === "::" || h === "[::]";'
        in _JS
    )


def test_browser_base_strips_the_ui_segment_not_a_substring() -> None:
    """前缀剥离按整段匹配 /ui：/zkai/ui/events → /zkai，而 /zkui/ui → /zkui。

    用 startsWith / split("/ui") 之类的写法会把含 ui 字母的前缀误剥，
    或在子路由（/ui/events）下推出错误前缀——钉住这条正则。
    """
    assert r"const m = location.pathname.match(/^(.*?)\/ui(?:\/|$)/);" in _JS
    assert 'return location.origin + (m ? m[1] : "");' in _JS


def test_loopback_helper_covers_the_usual_suspects() -> None:
    """回环判定要认得 127.0.0.1 / localhost / ::1（URL.hostname 带方括号）。"""
    assert (
        'return h === "127.0.0.1" || h === "localhost" || h === "::1" || h === "[::1]";'
        in _JS
    )


def test_all_snippets_share_the_same_url_source() -> None:
    """五种客户端片段与复制按钮都走 cgPublicUrl()，推导才能一处生效处处生效。"""
    assert "function cgSnippet(client) {\n  const url = cgPublicUrl();" in _JS
    assert 'cgCopy(cgPublicUrl(), "base_url 已复制")' in _JS


# --------------------------------------------------------------------------- #
# 2. 漂移告警：说出来，但不改值
# --------------------------------------------------------------------------- #


def test_warn_element_lives_in_the_public_zone() -> None:
    """告警节点在公网调用区（base_url 输入框之后、复制按钮之前）。"""
    assert 'id="cg-url-warn"' in _JS
    assert _JS.index('id="cg-pub-base"') < _JS.index('id="cg-url-warn"')
    assert _JS.index('id="cg-url-warn"') < _JS.index('id="cg-btn-copyurl"')


def test_drift_warning_fires_only_between_two_non_loopback_hosts() -> None:
    """配置主机 ≠ 访问主机且两者都非回环才告警。

    回环一侧不参与：本机开发配置就是回环，SSH 隧道访问也是回环，
    这两种情况弹「换服务器了吗」是误报。
    """
    assert (
        "if (cfgHost && !cgIsUnusableHost(cfgHost) && !cgIsLoopback(here) && cfgHost !== here) {"
        in _warn_block()
    )


def test_drift_warning_tells_the_operator_what_to_fix() -> None:
    """告警必须点名真相源（.env 的 ZKAI_PUBLIC_BASE_URL）和重启动作。

    只说「不一致」不给修法，运营者还是要翻文档——这条告警的价值就是把
    2026-11-16 那次事故的排查结论直接摆在面板上。
    """
    block = _warn_block()
    assert "不一致" in block
    assert "ZKAI_PUBLIC_BASE_URL" in block
    assert "重启网关" in block
    assert 'urlWarn.style.color = "var(--err)";' in block


def test_derived_note_condition_mirrors_the_fallback_condition() -> None:
    """灰色说明的触发条件必须与 cgPublicUrl 的推导条件逐字对齐。

    两处条件一旦漂移（比如一处认空配置、另一处不认），面板就会「显示
    推导值却说按配置生成」或反过来——比不提示更误导。
    """
    assert (
        "} else if (!cgIsLoopback(here) && (!configured || cgIsUnusableHost(cfgHost))) {"
        in _warn_block()
    )
    assert "推导" in _warn_block()


def test_warning_never_rewrites_the_displayed_url() -> None:
    """告警只说话、不改值：cg-pub-base 的赋值全文件只有一处，且在告警块外。

    静默改值 = 前端覆盖服务端真相源，正是这次设计刻意排除的行为。
    """
    assert _JS.count('$("#cg-pub-base").value = cgPublicUrl();') == 1
    assert "cg-pub-base" not in _warn_block()
