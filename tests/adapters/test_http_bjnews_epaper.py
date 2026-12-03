from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest
import requests

from src.adapters import http_bjnews_epaper as xjb

FIXTURE_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "xjb"
BASE = "https://epaper.bjnews.com.cn"
DATA_URL = f"{BASE}/html/2026/20261203/data.json"
TARGET_URL = (
    f"{BASE}/html/2026/20261203/20261203_A07/"
    "20261203_A07_02_984_2128147905242992642.html"
)


def _fixture_bytes(name: str) -> bytes:
    return (FIXTURE_DIR / name).read_bytes()


def _response(content: bytes = b"", *, status_code: int = 200, url: str = "") -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response._content = content
    response.encoding = "utf-8"
    response.url = url
    if status_code in (301, 302):
        response.headers["Location"] = f"{BASE}/"
    return response


class _FakeSession:
    def __init__(self, responses: dict[str, requests.Response]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, bool]] = []

    def get(self, url: str, *, timeout: float, allow_redirects: bool = True) -> requests.Response:
        self.calls.append((url, allow_redirects))
        if url not in self.responses:
            raise requests.ConnectionError(f"unexpected url {url}")
        return self.responses[url]

    def close(self) -> None:  # pragma: no cover - session is caller-owned in tests
        pass


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("XJB_DATE", "XJB_BASE_URL", "XJB_TIMEOUT", "XJB_DELAY"):
        monkeypatch.delenv(name, raising=False)


def _live_session() -> _FakeSession:
    return _FakeSession(
        {
            f"{BASE}/": _response(_fixture_bytes("home.html")),
            DATA_URL: _response(_fixture_bytes("data_20261203.json")),
        }
    )


def test_home_refresh_points_to_latest_issue() -> None:
    html = _fixture_bytes("home.html").decode("utf-8")
    assert xjb.parse_home_issue_date(html) == "20261203"


def test_home_without_issue_link_is_a_failure() -> None:
    with pytest.raises(RuntimeError, match="最新一期"):
        xjb.parse_home_issue_date("<html><body>维护中</body></html>")


def test_list_issue_items_follows_home_and_reads_data_json() -> None:
    session = _live_session()

    items = xjb.list_issue_items(session=session)

    assert [url for url, _ in session.calls] == [f"{BASE}/", DATA_URL]
    # 不跟随重定向：站方用 301 回首页表示「这一期不存在」
    assert all(allow is False for _, allow in session.calls)
    # 26 条里有 4 条头版导读提示条（正文只有「A04·北京」）被跳过
    assert len(items) == 25
    target = next(item for item in items if item.url == TARGET_URL)
    assert target.article_id == "xjb:2128147905242992642"
    assert target.title == "17名选手登台开讲 传递经典力量"
    assert target.page_name == "A07版 北京新闻"
    assert target.publish_date == "2026-12-03"
    assert target.introtitle is not None and target.introtitle.startswith("“书香青春")
    assert not target.introtitle.startswith("（")


def test_front_page_teasers_are_skipped_but_photo_news_is_kept() -> None:
    items = xjb.list_issue_items(session=_live_session())

    front = [item for item in items if item.page_name.startswith("A01")]
    assert [item.title for item in front] == ["歼-16首场“热身”"]
    ids = {item.article_id for item in items}
    assert "xjb:2128147904571904001" not in ids  # 「2030年北京初步建成花园城市」导读条
    assert len(ids) == len(items)


def test_two_line_titles_are_joined() -> None:
    items = xjb.list_issue_items(session=_live_session())
    titles = {item.title for item in items}

    assert "没收110万罚款1900元 加油站作弊代价不该这么轻" in titles
    assert "联合国报告：中国首次迈入“极高人类发展水平”" in titles


def test_withdrawn_articles_are_skipped() -> None:
    data = [
        {
            "pageNo": "A02",
            "pageName": "社论",
            "withdrawList": ["20261203_A02_01_1_111111111.html"],
            "onePageArticleList": [
                {"mainTitle": "撤稿", "articleHref": "20261203_A02_01_1_111111111.html", "articleContent": "正文"},
                {"mainTitle": "保留", "articleHref": "20261203_A02_02_2_222222222.html", "articleContent": "正文"},
            ],
        }
    ]

    items = xjb.parse_issue_data(data, "20261203")

    assert [item.title for item in items] == ["保留"]
    assert items[0].url == f"{BASE}/html/2026/20261203/20261203_A02/20261203_A02_02_2_222222222.html"


def test_explicit_date_skips_home_and_redirect_means_not_published(monkeypatch) -> None:
    monkeypatch.setenv("XJB_DATE", "2026-12-06")
    data_url = f"{BASE}/html/2026/20261206/data.json"
    session = _FakeSession({data_url: _response(status_code=301)})

    with pytest.raises(xjb.XjbIssueNotPublished, match="20261206"):
        xjb.list_issue_items(session=session)
    assert [url for url, _ in session.calls] == [data_url]


@pytest.mark.parametrize("status_code", [500, 503])
def test_server_errors_are_real_failures(status_code: int) -> None:
    session = _FakeSession(
        {
            f"{BASE}/": _response(_fixture_bytes("home.html")),
            DATA_URL: _response(status_code=status_code),
        }
    )

    with pytest.raises(requests.HTTPError):
        xjb.list_issue_items(session=session)


def test_network_errors_are_real_failures() -> None:
    with pytest.raises(requests.ConnectionError):
        xjb.list_issue_items(session=_FakeSession({}))


def test_data_json_without_articles_is_a_parse_failure() -> None:
    session = _FakeSession(
        {
            f"{BASE}/": _response(_fixture_bytes("home.html")),
            DATA_URL: _response(b"[]"),
        }
    )

    with pytest.raises(RuntimeError, match="未解析出稿件"):
        xjb.list_issue_items(session=session)


def _item(url: str = TARGET_URL, title: str = "占位") -> xjb.XjbIssueItem:
    return xjb.XjbIssueItem(
        article_id=xjb.make_article_id(url),
        title=title,
        url=url,
        publish_date="2026-12-03",
        page_name="A07版 北京新闻",
        introtitle=None,
    )


def test_parse_article_reads_title_introtitle_and_body() -> None:
    html = _fixture_bytes("article_A07_02.html").decode("utf-8")

    article = xjb.parse_article(html, _item())

    assert article.title == "17名选手登台开讲 传递经典力量"
    assert article.introtitle is not None and "我爱上了一本书" in article.introtitle
    assert article.subtitle is None
    assert article.content_markdown.startswith("“有人会说，90年前的事")
    assert "新京报记者" in article.content_markdown
    assert "北京市委教育工委副书记" in article.content_markdown
    # 正文末尾的「更多详细新闻请浏览新京报网」不在正文容器里
    assert "更多详细新闻" not in article.content_markdown
    assert "<img" not in article.content_markdown


def test_parse_article_merges_subtitle_into_title() -> None:
    html = _fixture_bytes("article_A03_01_subtitle.html").decode("utf-8")

    article = xjb.parse_article(html, _item())

    assert article.title.startswith("习近平和彭丽媛同金正恩夫妇茶叙——强调中朝")


def test_parse_article_two_line_title() -> None:
    html = _fixture_bytes("article_A02_02_two_line_title.html").decode("utf-8")

    article = xjb.parse_article(html, _item())

    assert article.title == "没收110万罚款1900元 加油站作弊代价不该这么轻"


def test_image_only_article_is_kept_with_empty_body() -> None:
    html = (
        '<div class="article-detail"><div class="title-box"><h4></h4><h1>广告</h1><h3></h3></div>'
        '<div class="content"><p>　　</p><p><img src="//epfile.bjnews.com.cn/a.jpg"></p></div></div>'
    )

    article = xjb.parse_article(html, _item(title="广告"))

    assert article.title == "广告"
    assert article.content_markdown == ""


def test_missing_content_container_is_a_failure() -> None:
    with pytest.raises(RuntimeError, match="detail"):
        xjb.parse_article("<html><body>改版了</body></html>", _item())


def test_fetch_article_redirect_is_a_failure() -> None:
    session = _FakeSession({TARGET_URL: _response(status_code=301)})

    with pytest.raises(RuntimeError, match="301"):
        xjb.fetch_article(_item(), session=session)


def test_rows_use_beijing_news_source_and_page_summary() -> None:
    html = _fixture_bytes("article_A07_02.html").decode("utf-8")
    item = _item()
    item.introtitle = "引题"
    fetched_at = datetime(2026, 12, 3, tzinfo=timezone.utc)

    feed = xjb.article_to_feed_row(item, fetched_at=fetched_at)
    detail = xjb.article_to_detail_row(xjb.parse_article(html, item), detail_fetched_at=fetched_at)

    assert feed["source"] == detail["source"] == "新京报"
    assert feed["article_id"] == detail["article_id"] == "xjb:2128147905242992642"
    assert feed["summary"] == "A07版 北京新闻｜引题"
    assert detail["summary"].startswith("A07版 北京新闻｜“书香青春")
    assert feed["publish_time_iso"].isoformat() == "2026-12-03T00:00:00+08:00"
    assert detail["detail_fetched_at"] == fetched_at
    assert detail["content_markdown"]


def test_make_article_id_falls_back_to_filename() -> None:
    assert xjb.make_article_id(TARGET_URL) == "xjb:2128147905242992642"
    assert xjb.make_article_id(f"{BASE}/html/x/abc.html") == "xjb:abc"


def test_resolve_issue_date_validates_format() -> None:
    assert xjb.resolve_issue_date("20261203") == "20261203"
    assert xjb.resolve_issue_date("2026-12-03") == "20261203"
    assert xjb.resolve_issue_date("") is None
    with pytest.raises(ValueError):
        xjb.resolve_issue_date("2026/12/03")
