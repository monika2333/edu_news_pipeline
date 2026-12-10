from __future__ import annotations

from datetime import datetime, timezone

import pytest
import requests

from src.adapters import http_bjd_epapers
from src.adapters.http_bjd_epapers import BJQN_PAPER, BJSB_PAPER, FZXB_PAPER

PAPERINDEX_HTML = (
    '<script type="text/javascript">'
    'window.location.href="./mobile/2026/20261210/20261210_m.html?v="'
    "+new Date().valueOf();;</script>"
)


def _issue_html(prefix: str) -> str:
    return f"""\
<div class="nav-items">
  <div class="nav-panel-heading">第1版 头版</div>
  <ul class="nav-list-group">
    <li><a data-newid="{prefix}2026121000101" data-href="./20261210_001/content_20261210_001_1.htm#page0">校园新闻</a></li>
  </ul>
</div>
"""


ARTICLE_HTML = """\
<font id="main-title"><b>正文标题</b></font>
<span id="date">2026年12月10日</span>
<div class="content my-gallery" id="content"><p>校园相关内容。</p></div>
"""

IMAGE_ONLY_HTML = """\
<font id="main-title">■广告</font>
<span id="date">2026年12月10日</span>
<div class="content my-gallery" id="content"><p><img data-src="./a.jpg"/></p></div>
"""


class _FakeResponse:
    def __init__(self, content: bytes, *, status_code: int = 200) -> None:
        self.content = content
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error", response=self)


class _FakeSession:
    def __init__(self, responses: dict[str, _FakeResponse]) -> None:
        self.urls: list[str] = []
        self._responses = responses

    def get(self, url: str, timeout: float) -> _FakeResponse:
        self.urls.append(url)
        for marker, response in self._responses.items():
            if marker in url:
                return response
        return _FakeResponse(ARTICLE_HTML.encode("utf-8"))

    def close(self) -> None:
        return None


@pytest.mark.parametrize(
    ("paper", "root"),
    [
        (BJSB_PAPER, "https://bjsbdzb.bjd.com.cn/bjsb"),
        (BJQN_PAPER, "https://bqbdzb.bjd.com.cn/bjqn"),
        (FZXB_PAPER, "https://bjrbdzb.bjd.com.cn/fzxb"),
    ],
)
def test_list_issue_items_follows_each_paperindex_and_prefixes_ids(monkeypatch, paper, root) -> None:
    monkeypatch.delenv(f"{paper.env_prefix}_DATE", raising=False)
    monkeypatch.delenv(f"{paper.env_prefix}_BASE_URL", raising=False)
    session = _FakeSession(
        {
            "paperindex.htm": _FakeResponse(PAPERINDEX_HTML.encode("utf-8")),
            "20261210_m.html": _FakeResponse(_issue_html(paper.source_key).encode("utf-8")),
        }
    )

    items = http_bjd_epapers.list_issue_items(paper, session=session)  # type: ignore[arg-type]

    assert session.urls == [
        f"{root}/paperindex.htm",
        f"{root}/mobile/2026/20261210/20261210_m.html",
    ]
    assert [item.article_id for item in items] == [
        f"{paper.source_key}:{paper.source_key}2026121000101"
    ]


def test_date_env_is_per_paper(monkeypatch) -> None:
    monkeypatch.setenv("BJSB_DATE", "20261209")
    monkeypatch.setenv("BJWB_DATE", "20261101")
    monkeypatch.delenv("BJSB_BASE_URL", raising=False)
    session = _FakeSession(
        {"20261209_m.html": _FakeResponse(_issue_html("bjsb").encode("utf-8"))}
    )

    http_bjd_epapers.list_issue_items(BJSB_PAPER, session=session)  # type: ignore[arg-type]

    assert session.urls == [
        "https://bjsbdzb.bjd.com.cn/bjsb/mobile/2026/20261209/20261209_m.html"
    ]


def test_404_issue_is_not_published_and_named_after_the_paper(monkeypatch) -> None:
    monkeypatch.setenv("BJQN_DATE", "20261211")
    session = _FakeSession({"20261211_m.html": _FakeResponse(b"", status_code=404)})

    with pytest.raises(
        http_bjd_epapers.BjdEpaperIssueNotPublished, match="北京青年报 20261211 期尚未上线"
    ):
        http_bjd_epapers.list_issue_items(BJQN_PAPER, session=session)  # type: ignore[arg-type]


def test_real_http_failure_is_not_swallowed(monkeypatch) -> None:
    monkeypatch.setenv("FZXB_DATE", "20261210")
    session = _FakeSession({"20261210_m.html": _FakeResponse(b"", status_code=503)})

    with pytest.raises(requests.HTTPError):
        http_bjd_epapers.list_issue_items(FZXB_PAPER, session=session)  # type: ignore[arg-type]


def test_empty_issue_page_is_a_real_failure(monkeypatch) -> None:
    monkeypatch.setenv("FZXB_DATE", "20261210")
    session = _FakeSession({"20261210_m.html": _FakeResponse(b"<html></html>")})

    with pytest.raises(RuntimeError, match="北京城市副中心报 20261210 期页面未解析出稿件"):
        http_bjd_epapers.list_issue_items(FZXB_PAPER, session=session)  # type: ignore[arg-type]


@pytest.mark.parametrize("paper", [BJSB_PAPER, BJQN_PAPER, FZXB_PAPER])
def test_rows_use_paper_name_and_image_only_page_is_not_a_failure(monkeypatch, paper) -> None:
    monkeypatch.setenv(f"{paper.env_prefix}_DATE", "20261210")
    session = _FakeSession(
        {
            "20261210_m.html": _FakeResponse(_issue_html(paper.source_key).encode("utf-8")),
            "content_20261210_001_1": _FakeResponse(IMAGE_ONLY_HTML.encode("utf-8")),
        }
    )
    item = http_bjd_epapers.list_issue_items(paper, session=session)[0]  # type: ignore[arg-type]
    article = http_bjd_epapers.fetch_article(paper, item, session=session)  # type: ignore[arg-type]
    now = datetime(2026, 12, 10, tzinfo=timezone.utc)

    feed_row = http_bjd_epapers.article_to_feed_row(paper, item, fetched_at=now)
    detail_row = http_bjd_epapers.article_to_detail_row(paper, article, detail_fetched_at=now)

    assert article.content_markdown == ""
    assert feed_row["source"] == paper.source_name
    assert detail_row["source"] == paper.source_name
