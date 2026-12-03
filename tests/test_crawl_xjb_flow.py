from __future__ import annotations

from typing import Any, Optional, Sequence

import pytest
import requests

from src.adapters.http_bjnews_epaper import XjbArticle, XjbIssueItem, XjbIssueNotPublished
from src.business_config import (
    SOURCE_BY_KEY,
    validate_crawl_sources,
    validate_epaper_sources,
)
from src.workers import crawl_sources


class _DummyIngestNamespace:
    def __init__(self, adapter: _DummyAdapter) -> None:
        self._adapter = adapter

    def upsert_raw_feed_rows(self, rows: Sequence[dict[str, Any]]) -> int:
        self._adapter.feed_rows = list(rows)
        return len(rows)

    def get_raw_ids_missing_content(self, article_ids: Sequence[str]) -> set[str]:
        return {
            article_id
            for article_id in article_ids
            if article_id in self._adapter.missing_ids
        }

    def update_raw_details(self, rows: Sequence[dict[str, Any]]) -> int:
        self._adapter.detail_rows = list(rows)
        return len(rows)

    def upsert_filtered(self, rows: Sequence[dict[str, Any]]) -> int:
        self._adapter.filtered_rows = list(rows)
        return len(rows)


class _DummyAdapter:
    def __init__(self, missing_ids: Optional[set[str]] = None) -> None:
        self.missing_ids = missing_ids or set()
        self.feed_rows: Optional[list[dict[str, Any]]] = None
        self.detail_rows: Optional[list[dict[str, Any]]] = None
        self.filtered_rows: Optional[list[dict[str, Any]]] = None
        self.ingest = _DummyIngestNamespace(self)


def _item(article_id: str, title: str) -> XjbIssueItem:
    return XjbIssueItem(
        article_id=article_id,
        title=title,
        url=f"https://epaper.bjnews.com.cn/html/2026/20261203/20261203_A07/x_{article_id[4:]}.html",
        publish_date="2026-12-03",
        page_name="A07版 北京新闻",
        introtitle=None,
    )


def _article(item: XjbIssueItem, content: str) -> XjbArticle:
    return XjbArticle(
        article_id=item.article_id,
        title=item.title,
        url=item.url,
        publish_date=item.publish_date,
        content_markdown=content,
        page_name=item.page_name,
        introtitle=None,
        subtitle=None,
    )


def test_xjb_is_an_epaper_source_with_alias() -> None:
    definition = SOURCE_BY_KEY["xjb"]

    assert definition.display_name == "新京报"
    assert definition.epaper is True
    assert definition.requires_accounts is False
    with pytest.raises(ValueError, match="电子报来源"):
        validate_crawl_sources(["xjb"])
    assert validate_crawl_sources(["xjb"], allow_epaper=True) == ["xjb"]
    assert validate_epaper_sources(["bjnews"]) == ["xjb"]


def test_xjb_flow_uses_beijing_news_source_and_queues_keyword_hits(monkeypatch) -> None:
    first = _item("xjb:2128147905242992642", "首都大学生演讲比赛")
    second = _item("xjb:2128147905280741378", "大跳台世界杯")

    def fake_list_issue_items(*, limit=None, timeout=None):
        return [first, second, first]

    def fake_fetch_article(item: XjbIssueItem, *, timeout=None):
        content = "市委教育工委举办大学生读书活动。" if item.article_id == first.article_id else "体育新闻。"
        return _article(item, content)

    monkeypatch.setattr(crawl_sources, "xjb_list_issue_items", fake_list_issue_items)
    monkeypatch.setattr(crawl_sources, "xjb_fetch_article", fake_fetch_article)
    adapter = _DummyAdapter(missing_ids={first.article_id, second.article_id})

    stats = crawl_sources._run_xjb_flow(
        adapter=adapter,
        keywords=["教育"],
        remaining_limit=10,
        timeout_value=5.0,
        delay_value=0.0,
    )

    assert stats["consumed"] == 2
    assert stats["ok"] == 2
    assert stats["skipped"] == 1
    assert adapter.feed_rows is not None and {row["source"] for row in adapter.feed_rows} == {"新京报"}
    assert adapter.filtered_rows is not None and len(adapter.filtered_rows) == 1
    assert adapter.filtered_rows[0]["article_id"] == first.article_id
    assert adapter.filtered_rows[0]["source"] == "新京报"


def test_xjb_flow_reports_unpublished_issue_without_counting_failure(monkeypatch, capsys) -> None:
    def fake_list_issue_items(*, limit=None, timeout=None):
        raise XjbIssueNotPublished("新京报 20261206 期尚未上线")

    monkeypatch.setattr(crawl_sources, "xjb_list_issue_items", fake_list_issue_items)
    adapter = _DummyAdapter(missing_ids=set())

    stats = crawl_sources._run_xjb_flow(
        adapter=adapter,
        keywords=["教育"],
        remaining_limit=10,
        timeout_value=5.0,
        delay_value=0.0,
    )

    assert stats == {"consumed": 0, "ok": 0, "failed": 0, "skipped": 0}
    assert adapter.feed_rows is None
    assert "新京报 20261206 期尚未上线" in capsys.readouterr().out


@pytest.mark.parametrize(
    "error",
    [
        requests.HTTPError("500 Server Error"),
        requests.ConnectionError("connection reset"),
        RuntimeError("新京报 20261203 期未解析出稿件"),
    ],
    ids=["http-500", "network", "parse-failure"],
)
def test_xjb_flow_keeps_real_failures_visible(monkeypatch, error: Exception) -> None:
    def fake_list_issue_items(*, limit=None, timeout=None):
        raise error

    monkeypatch.setattr(crawl_sources, "xjb_list_issue_items", fake_list_issue_items)

    with pytest.raises(type(error)):
        crawl_sources._run_xjb_flow(
            adapter=_DummyAdapter(missing_ids=set()),
            keywords=["教育"],
            remaining_limit=10,
            timeout_value=5.0,
            delay_value=0.0,
        )


def test_xjb_flow_keeps_image_only_article_with_empty_content(monkeypatch) -> None:
    image_page = _item("xjb:2128147900000000001", "广告")

    monkeypatch.setattr(crawl_sources, "xjb_list_issue_items", lambda **_kwargs: [image_page])
    monkeypatch.setattr(
        crawl_sources,
        "xjb_fetch_article",
        lambda item, *, timeout=None: _article(item, ""),
    )
    adapter = _DummyAdapter(missing_ids={image_page.article_id})

    stats = crawl_sources._run_xjb_flow(
        adapter=adapter,
        keywords=["教育"],
        remaining_limit=10,
        timeout_value=5.0,
        delay_value=0.0,
    )

    assert stats["failed"] == 0
    assert stats["ok"] == 1
    assert adapter.detail_rows is not None and len(adapter.detail_rows) == 1
