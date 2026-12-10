"""北京日报客户端「看报」页里的三份电子报：北京商报、北京青年报、北京城市副中心报。

「看报」页（``mobile.bjd.com.cn/pages/paper?paper=<code>``）只是把各报的
``paperindex.htm`` 嵌进 iframe。三份报纸与北京日报、北京晚报同属北京日报报业
集团的数字报平台，mobile 版式一致，只是主机名 / 站点前缀不同：

- 北京商报 ``bjsbdzb.bjd.com.cn/bjsb``
- 北京青年报 ``bqbdzb.bjd.com.cn/bjqn``
- 北京城市副中心报 ``bjrbdzb.bjd.com.cn/fzxb``

所以刊期定位（跟随 ``paperindex.htm`` 抓最新一期）、纯图片版不算失败等口径与
北京晚报完全一致，直接复用 ``http_bjwb`` 的实现；本模块只给出各报自己的配置
（站点前缀、来源名、``<PREFIX>_*`` 环境变量）。同平台再加报纸时在这里加一份
配置即可。

北京商报稿件来源名与官网教育频道来源 ``bbtnews`` 同为「北京商报」；报纸版与
网站版的跨来源重复稿可以接受（与新京报电子报 / 新京号同口径）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

import requests

from src.adapters.http_bjrb import DEFAULT_DELAY, DEFAULT_TIMEOUT
from src.adapters.http_bjwb import (
    BjwbArticle as BjdEpaperArticle,
    BjwbIssueItem as BjdEpaperIssueItem,
    PaperindexEpaper,
)
from src.adapters.http_bjwb import article_to_detail_row as _paper_article_to_detail_row
from src.adapters.http_bjwb import article_to_feed_row as _paper_article_to_feed_row
from src.adapters.http_bjwb import fetch_article as _paper_fetch_article
from src.adapters.http_bjwb import list_issue_items as _paper_list_issue_items


class BjdEpaperIssueNotPublished(RuntimeError):
    """刊期尚未上线；调用方记一行后跳过本轮，不计入失败来源。"""


BJSB_PAPER = PaperindexEpaper(
    source_key="bjsb",
    source_name="北京商报",
    default_base_url="https://bjsbdzb.bjd.com.cn/bjsb",
    env_prefix="BJSB",
    not_published=BjdEpaperIssueNotPublished,
)
BJQN_PAPER = PaperindexEpaper(
    source_key="bjqn",
    source_name="北京青年报",
    default_base_url="https://bqbdzb.bjd.com.cn/bjqn",
    env_prefix="BJQN",
    not_published=BjdEpaperIssueNotPublished,
)
FZXB_PAPER = PaperindexEpaper(
    source_key="fzxb",
    source_name="北京城市副中心报",
    default_base_url="https://bjrbdzb.bjd.com.cn/fzxb",
    env_prefix="FZXB",
    not_published=BjdEpaperIssueNotPublished,
)

PAPERS: dict[str, PaperindexEpaper] = {
    paper.source_key: paper for paper in (BJSB_PAPER, BJQN_PAPER, FZXB_PAPER)
}


def list_issue_items(
    paper: PaperindexEpaper,
    *,
    issue_date: Optional[str] = None,
    limit: Optional[int] = None,
    base_url: Optional[str] = None,
    timeout: Optional[float] = None,
    session: Optional[requests.Session] = None,
) -> list[BjdEpaperIssueItem]:
    return _paper_list_issue_items(
        issue_date=issue_date,
        limit=limit,
        base_url=base_url,
        timeout=timeout,
        session=session,
        paper=paper,
    )


def fetch_article(
    paper: PaperindexEpaper,
    item: BjdEpaperIssueItem,
    *,
    timeout: Optional[float] = None,
    session: Optional[requests.Session] = None,
) -> BjdEpaperArticle:
    return _paper_fetch_article(item, timeout=timeout, session=session, paper=paper)


def article_to_feed_row(
    paper: PaperindexEpaper,
    item: BjdEpaperIssueItem,
    *,
    fetched_at: datetime,
) -> dict[str, Any]:
    return _paper_article_to_feed_row(item, fetched_at=fetched_at, paper=paper)


def article_to_detail_row(
    paper: PaperindexEpaper,
    article: BjdEpaperArticle,
    *,
    detail_fetched_at: datetime,
) -> dict[str, Any]:
    return _paper_article_to_detail_row(
        article,
        detail_fetched_at=detail_fetched_at,
        paper=paper,
    )


__all__ = [
    "BJQN_PAPER",
    "BJSB_PAPER",
    "BjdEpaperArticle",
    "BjdEpaperIssueItem",
    "BjdEpaperIssueNotPublished",
    "DEFAULT_DELAY",
    "DEFAULT_TIMEOUT",
    "FZXB_PAPER",
    "PAPERS",
    "article_to_detail_row",
    "article_to_feed_row",
    "fetch_article",
    "list_issue_items",
]
