from __future__ import annotations

import time
from typing import Any, Optional

import pytest
import requests

from src.adapters import (
    account_profiles,
    http_21jingji,
    http_beijinghao,
    http_btime,
    http_chinadaily,
    http_qianlong,
    http_tencent,
    http_toutiao,
    http_xinjinghao,
)


class _Response:
    def __init__(
        self,
        *,
        status_code: int = 200,
        text: str = "",
        payload: Optional[dict[str, Any]] = None,
    ) -> None:
        self.status_code = status_code
        self.text = text
        self.encoding = "utf-8"
        self.apparent_encoding = "utf-8"
        self._payload = payload

    def json(self) -> dict[str, Any]:
        if self._payload is None:
            raise requests.JSONDecodeError("invalid", "", 0)
        return self._payload

    def raise_for_status(self) -> None:
        return None


class _Session:
    def __init__(self, response: _Response) -> None:
        self.response = response
        self.calls: list[dict[str, Any]] = []
        self.headers: dict[str, str] = {}

    def get(self, url: str, **kwargs: Any) -> _Response:
        self.calls.append({"url": url, **kwargs})
        return self.response


class _FailingSession(_Session):
    def get(self, url: str, **kwargs: Any) -> _Response:
        self.calls.append({"url": url, **kwargs})
        raise requests.Timeout("slow profile")


def test_tencent_name_uses_official_profile_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(_Response(payload={"ret": 0, "userinfo": {"nick": " 中国网 "}}))
    monkeypatch.setattr(http_tencent, "_session", lambda: session)

    name = account_profiles.resolve_account_name(
        "tencent",
        normalized_identifier="author-1",
        profile_url="https://news.qq.com/omn/author/author-1",
        timeout=8,
    )

    assert name == "中国网"
    assert session.calls[0]["url"] == http_tencent.AUTHOR_INFO_API
    assert session.calls[0]["params"]["guestSuid"] == "author-1"


def test_tencent_name_tightens_timeout_and_sends_one_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FailingSession(_Response())
    monkeypatch.setattr(http_tencent, "_session", lambda: session)
    monkeypatch.setattr(http_tencent.time, "sleep", lambda _delay: None)

    with pytest.raises(account_profiles.AccountNameUnavailable):
        account_profiles.resolve_account_name(
            "tencent",
            normalized_identifier="author-1",
            profile_url="https://news.qq.com/omn/author/author-1",
            timeout=60,
        )

    assert len(session.calls) == 1
    assert session.calls[0]["timeout"] == 8


def test_fetch_author_profile_defaults_to_ten_seconds_and_three_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FailingSession(_Response())
    monkeypatch.setattr(http_tencent.time, "sleep", lambda _delay: None)

    with pytest.raises(requests.Timeout):
        http_tencent.fetch_author_profile("author-1", session=session)

    assert len(session.calls) == 3
    assert [call["timeout"] for call in session.calls] == [10, 10, 10]


def test_btime_name_uses_create_name_from_list_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(
        _Response(
            payload={
                "code": 0,
                "data": {
                    "data": [
                        {
                            "data": {
                                "create_uid": "2874221",
                                "create_name": " BRTV新闻 社会新闻 ",
                            }
                        }
                    ]
                },
            }
        )
    )
    monkeypatch.setattr(http_btime, "_session", lambda: session)

    name = account_profiles.resolve_account_name(
        "btime",
        normalized_identifier="2874221",
        profile_url="https://record.btime.com/show?uid=2874221",
        timeout=8,
    )

    assert name == "BRTV新闻 社会新闻"
    assert session.calls[0]["url"] == http_btime.LIST_API_URL
    assert session.calls[0]["headers"] == {
        "Referer": "https://record.btime.com/show?uid=2874221"
    }


def test_btime_btv_column_name_comes_from_column_page_title(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(
        _Response(text="<html><head><title>北京您早_北京时间</title></head></html>")
    )
    monkeypatch.setattr(http_btime, "_session", lambda: session)

    name = account_profiles.resolve_account_name(
        "btime",
        normalized_identifier="btv:btvxw_bjnz",
        profile_url="https://www.btime.com/btv/btvxw_bjnz",
        timeout=8,
    )

    assert name == "北京您早"
    assert session.calls[0]["url"] == "https://www.btime.com/btv/btvxw_bjnz"


def test_beijinghao_name_uses_column_page_title_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(_Response(text="<html><title> 现代教育报 </title></html>"))
    monkeypatch.setattr(http_beijinghao, "_session", lambda: session)

    name = account_profiles.resolve_account_name(
        "beijinghao",
        normalized_identifier="6142fe79e4b0a8b3e76510d9",
        profile_url=(
            "https://peking.bjd.com.cn/bjhrootcolumn/system/"
            "6142fe79e4b0a8b3e76510d9"
        ),
        timeout=8,
    )

    assert name == "现代教育报"


@pytest.mark.parametrize("unknown", [False, True])
def test_beijinghao_client_channel_name_comes_from_home_api(
    monkeypatch: pytest.MonkeyPatch,
    unknown: bool,
) -> None:
    session = _Session(
        _Response(payload={"active": {"alias": " 城事 "}, "unknownColumn": unknown})
    )
    monkeypatch.setattr(http_beijinghao, "_session", lambda: session)
    url = "https://mobile.bjd.com.cn/?column=5b1a1310e4b03aa54d764015"

    def resolve() -> str:
        return account_profiles.resolve_account_name(
            "beijinghao", normalized_identifier=url, profile_url=url, timeout=8
        )

    if unknown:
        # 编号不存在时站点返回默认频道，不能把默认频道名当成账号名
        with pytest.raises(account_profiles.AccountNameUnavailable, match="没有这个频道"):
            resolve()
    else:
        assert resolve() == "城事"
    assert session.calls[0]["url"].startswith("https://mobile.bjd.com.cn/api/mobile/home?")


def test_beijinghao_client_category_name_comes_from_category_manifest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 客户端栏目分类页的 <title> 是空串（JS 事后写入），名称必须取自
    # 页面渲染标题用的栏目分类清单。
    session = _Session(
        _Response(
            payload={
                "code": 0,
                "data": [
                    {
                        "uuid": "5ba1f926e4b0976ea0d9a0fc",
                        "name": "产经新闻（标准）",
                        "categories": [
                            {"uuid": "6095f818e4b054f0ea85207a", "name": " 教育 "}
                        ],
                    }
                ],
            }
        )
    )
    monkeypatch.setattr(http_beijinghao, "_session", lambda: session)

    name = account_profiles.resolve_account_name(
        "beijinghao",
        normalized_identifier=(
            "https://static.bjd.com.cn/static/category/"
            "?categoryId=6095f818e4b054f0ea85207a"
            "&channelId=5b165687a010550e5ddc0e6a"
            "&columnId=5ba1f926e4b0976ea0d9a0fc"
        ),
        profile_url=(
            "https://static.bjd.com.cn/static/category/"
            "?categoryId=6095f818e4b054f0ea85207a"
            "&channelId=5b165687a010550e5ddc0e6a"
            "&columnId=5ba1f926e4b0976ea0d9a0fc"
        ),
        timeout=8,
    )

    assert name == "教育"
    assert session.calls[0]["url"] == (
        "https://static.bjd.com.cn/mdms-res/category/json/"
        "5b165687a010550e5ddc0e6a/category.json"
    )


def test_xinjinghao_name_uses_account_info_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(
        _Response(payload={"code": 0, "data": {"institution_name": " 北京援藏 "}})
    )
    monkeypatch.setattr(http_xinjinghao, "_session", lambda: session)

    name = account_profiles.resolve_account_name(
        "xinjinghao",
        normalized_identifier="296",
        profile_url="https://m.bjnews.com.cn/mp/296",
        timeout=8,
    )

    assert name == "北京援藏"
    assert session.calls[0]["url"] == http_xinjinghao.ACCOUNT_INFO_API_URL
    assert session.calls[0]["params"] == {"xjh_id": "296"}


def test_xinjinghao_name_falls_back_to_profile_title(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(
        _Response(
            payload={"code": 500, "data": {}},
            text="<html><head><title>北京援藏的主页</title></head></html>",
        )
    )
    monkeypatch.setattr(http_xinjinghao, "_session", lambda: session)

    name = account_profiles.resolve_account_name(
        "xinjinghao",
        normalized_identifier="296",
        profile_url="https://m.bjnews.com.cn/mp/296",
        timeout=8,
    )

    assert name == "北京援藏"
    assert [call["url"] for call in session.calls] == [
        http_xinjinghao.ACCOUNT_INFO_API_URL,
        "https://m.bjnews.com.cn/mp/296",
    ]


def test_xinjinghao_name_falls_back_to_hidden_name_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(
        _Response(
            payload={"code": 500, "data": {}},
            text=(
                '<html><body><input id="xjh_name_hidden" value="北京援藏">'
                "</body></html>"
            ),
        )
    )
    monkeypatch.setattr(http_xinjinghao, "_session", lambda: session)

    name = account_profiles.resolve_account_name(
        "xinjinghao",
        normalized_identifier="296",
        profile_url="https://m.bjnews.com.cn/mp/296",
        timeout=8,
    )

    assert name == "北京援藏"


def test_xinjinghao_column_name_uses_column_page_heading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(
        _Response(
            text=(
                "<html><head><title>北京知道</title></head><body>"
                '<div class="clearfix head"><div class="fl name">'
                "<h3> 北京知道 </h3><p>已更新31篇</p></div></div>"
                "</body></html>"
            ),
        )
    )
    monkeypatch.setattr(http_xinjinghao, "_session", lambda: session)

    name = account_profiles.resolve_account_name(
        "xinjinghao",
        normalized_identifier="column:10200",
        profile_url="https://m.bjnews.com.cn/column/10200.html",
        timeout=8,
    )

    assert name == "北京知道"
    assert [call["url"] for call in session.calls] == [
        "https://m.bjnews.com.cn/column/10200.html"
    ]


def test_21jingji_name_uses_active_channel_nav(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(
        _Response(
            text=(
                "<html><head><title>宏观财经新闻_宏观经济政策与经济形势报道 - 21经济网</title></head>"
                '<body><div class="wrap nav-wrap"><div class="layout" id="navWrap">'
                '<a class="cur" href="/channel/politics">宏观</a>'
                '<a href="/channel/company">公司</a>'
                "</div></div></body></html>"
            )
        )
    )
    monkeypatch.setattr(http_21jingji, "_session", lambda: session)

    name = account_profiles.resolve_account_name(
        "21jingji",
        normalized_identifier="https://www.21jingji.com/channel/politics/",
        profile_url="https://www.21jingji.com/channel/politics/",
        timeout=8,
    )

    assert name == "宏观"
    assert session.calls[0]["url"] == "https://www.21jingji.com/channel/politics/"


def test_21jingji_name_falls_back_to_matching_nav_link_without_active_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(
        _Response(
            text=(
                "<html><head><title>宏观财经新闻_宏观经济政策与经济形势报道 - 21经济网</title></head>"
                '<body><div class="layout" id="navWrap">'
                '<a href="/channel/politics">宏观</a>'
                "</div></body></html>"
            )
        )
    )
    monkeypatch.setattr(http_21jingji, "_session", lambda: session)

    name = account_profiles.resolve_account_name(
        "21jingji",
        normalized_identifier="https://www.21jingji.com/channel/politics/",
        profile_url="https://www.21jingji.com/channel/politics/",
        timeout=8,
    )

    assert name == "宏观"


def test_chinadaily_name_uses_channel_page_title_without_site_suffix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(_Response(text="<html><title>地方资讯 - 中国日报网</title></html>"))
    monkeypatch.setattr(http_chinadaily, "_session", lambda: session)

    name = account_profiles.resolve_account_name(
        "chinadaily",
        normalized_identifier="https://cn.chinadaily.com.cn/6597728fa310af3247ffaeae",
        profile_url="https://cn.chinadaily.com.cn/6597728fa310af3247ffaeae",
        timeout=8,
    )

    assert name == "地方资讯"


def test_qianlong_name_uses_channel_page_title(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _ClosableSession(_Session):
        def close(self) -> None:
            return None

    session = _ClosableSession(_Response(text="<html><title>千龙网-教育</title></html>"))
    monkeypatch.setattr(http_qianlong, "_create_session", lambda _timeout: session)

    name = account_profiles.resolve_account_name(
        "qianlong",
        normalized_identifier="https://edu.qianlong.com",
        profile_url="https://edu.qianlong.com",
        timeout=8,
    )

    assert name == "千龙网-教育"


def test_toutiao_resolves_via_browser_feed_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: dict[str, Any] = {}

    def fake_fetch(
        token: str,
        profile_url: str,
        *,
        timeout_seconds: float,
    ) -> Optional[str]:
        observed["token"] = token
        observed["profile_url"] = profile_url
        observed["timeout_seconds"] = timeout_seconds
        return " 京报网 "

    monkeypatch.setattr(http_toutiao, "fetch_profile_display_name", fake_fetch)

    name = account_profiles.resolve_account_name(
        "toutiao",
        normalized_identifier="token-1",
        profile_url="https://www.toutiao.com/c/user/token/token-1/",
        timeout=30,
    )

    assert name == "京报网"
    assert observed["token"] == "token-1"
    assert observed["profile_url"] == "https://www.toutiao.com/c/user/token/token-1/"
    # 预算钳制在头条网页解析的上限，不透传更大的值
    assert observed["timeout_seconds"] == http_toutiao.PROFILE_NAME_TIMEOUT_SECONDS


def test_toutiao_maps_empty_feed_and_timeout_to_readable_reasons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_name(*_args: Any, **_kwargs: Any) -> Optional[str]:
        return None

    def timeout(*_args: Any, **_kwargs: Any) -> Optional[str]:
        raise TimeoutError("budget exhausted")

    monkeypatch.setattr(http_toutiao, "fetch_profile_display_name", no_name)
    with pytest.raises(
        account_profiles.AccountNameUnavailable,
        match="没有可用的账号名",
    ):
        account_profiles.resolve_account_name(
            "toutiao",
            normalized_identifier="token-1",
            profile_url="https://www.toutiao.com/c/user/token/token-1/",
            timeout=8,
        )

    monkeypatch.setattr(http_toutiao, "fetch_profile_display_name", timeout)
    with pytest.raises(
        account_profiles.AccountNameUnavailable,
        match="头条主页请求超时",
    ):
        account_profiles.resolve_account_name(
            "toutiao",
            normalized_identifier="token-1",
            profile_url="https://www.toutiao.com/c/user/token/token-1/",
            timeout=8,
        )


def test_toutiao_profile_name_extraction_prefers_source_over_media_name() -> None:
    assert http_toutiao._profile_display_name_from_feed(
        {"data": [{"source": " 人民网 ", "media_name": "忽略我"}]}
    ) == "人民网"
    assert http_toutiao._profile_display_name_from_feed(
        {"data": [{"title": "无来源行"}, {"media_name": " 备用名 "}]}
    ) == "备用名"
    assert http_toutiao._profile_display_name_from_feed({"data": []}) is None
    assert http_toutiao._profile_display_name_from_feed({}) is None


def test_m6_single_account_timeout_is_capped_at_eight_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_timeouts: list[float] = []

    class SlowWhenMisconfiguredSession(_Session):
        def get(self, url: str, **kwargs: Any) -> _Response:
            timeout = float(kwargs["timeout"])
            observed_timeouts.append(timeout)
            if timeout > 8.1:
                time.sleep(0.2)
            raise requests.Timeout("slow profile")

    session = SlowWhenMisconfiguredSession(_Response())
    monkeypatch.setattr(http_beijinghao, "_session", lambda: session)
    started = time.monotonic()

    with pytest.raises(account_profiles.AccountNameUnavailable, match="超时"):
        account_profiles.resolve_account_name(
            "beijinghao",
            normalized_identifier="column-1",
            profile_url="https://peking.bjd.com.cn/bjhrootcolumn/system/column-1",
            timeout=60,
        )

    assert time.monotonic() - started < 0.15
    assert len(observed_timeouts) == 2
    assert max(observed_timeouts) <= 8.0


def test_account_name_is_stripped_and_truncated_to_column_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(
        _Response(payload={"ret": 0, "userinfo": {"name": f" {'名' * 250} "}})
    )
    monkeypatch.setattr(http_tencent, "_session", lambda: session)

    name = account_profiles.resolve_account_name(
        "tencent",
        normalized_identifier="author-1",
        profile_url="https://news.qq.com/omn/author/author-1",
        timeout=8,
    )

    assert name == "名" * 200
