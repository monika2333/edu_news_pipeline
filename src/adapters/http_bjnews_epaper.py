"""新京报电子报（``https://epaper.bjnews.com.cn/``）来源 adapter。

站点知识（2026-12-03 实测，代码看不出来的部分）：

- 首页 ``/`` 是纯跳转页：``<meta http-equiv="refresh" content="0;URL=html/YYYY/
  YYYYMMDD/YYYYMMDD_A01/YYYYMMDD_A01_<n>.html">``，始终指向**站点当前最新一期**
  的头版。新一期约在前一天 23:30（北京时间）上传完毕。
- 版面页与正文页的版面目录、本版导读、上一版/下一版全部由 ``outline.js`` 在浏览器里
  渲染，HTML 里是空容器。真正的数据源是每期一个 ``html/YYYY/YYYYMMDD/data.json``：
  数组，每项是一个版面（``pageNo`` / ``pageName`` / ``pageHref``），版面下
  ``onePageArticleList`` 列出本版稿件（``mainTitle`` / ``primersTitleFront`` 引题 /
  ``articleHref`` 相对版面目录 / ``articleContent`` 只是前 120 字摘要）。
  因此列表阶段只请求一次 data.json，不需要逐版翻页。
- 头版的「导读」块是指向内页的提示条，正文只有一句 ``A04·北京``（版号·栏目），
  与内页正文重复且没有内容，列表阶段直接跳过。
- 不存在的刊期（还没上线或非出版日）：data.json 与正文页都 **301 到首页**，不是 404。
- 正文页结构：``.article-detail .title-box`` 里 ``h4`` 引题、``h1`` 主题（两行标题
  用 ``<br/>`` 分隔）、``h3`` 副题；``.about-article`` 里日期；``span.author`` 恒为空，
  记者署名写在正文段落里；正文在 ``.article-detail div.content``，图片一律剥离。
- 文件名末段是站方的长数字稿件 ID（``..._A07_02_984_2128147905242992642.html``），
  作为 ``article_id``（``xjb:2128147905242992642``）。
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from src.adapters.http_common import build_session, decode_response, html_to_markdown

BASE_URL = "https://epaper.bjnews.com.cn"
SOURCE_NAME = "新京报"
SOURCE_KEY = "xjb"
DEFAULT_TIMEOUT = 20.0
DEFAULT_DELAY = 0.3
CHINA_TZ = timezone(timedelta(hours=8))
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/129.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

REFRESH_URL_PATTERN = re.compile(r"refresh[^>]*?URL\s*=\s*[\"']?([^\"'\s>]+)", re.IGNORECASE)
ISSUE_PATH_DATE_PATTERN = re.compile(r"html/(\d{4})/(\d{8})/")
ARTICLE_ID_PATTERN = re.compile(r"_(\d{6,})\.html?$", re.IGNORECASE)
# 头版导读提示条：正文只有「A04·北京」这类版号·栏目
TEASER_PATTERN = re.compile(r"^[A-Z]{1,2}\d{1,3}\s*[·•．.]\s*\S{0,12}$")
SUBTITLE_DASH_PREFIX = re.compile(r"^[—–－―─-]+")
SUBTITLE_COLON_PREFIX = re.compile(r"^[：:]")
TAG_PATTERN = re.compile(r"<[^>]+>")
BR_PATTERN = re.compile(r"<br\s*/?>", re.IGNORECASE)
BREAK_JOIN_NO_SPACE = re.compile(r"[：:，,、；;！!？?—]$")
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


class XjbIssueNotPublished(RuntimeError):
    """新京报指定刊期尚未上线（站方对不存在的刊期 301 到首页）。

    与抓取故障区分：流程层只记一行后跳过，不计入失败来源；网络错误、5xx、
    data.json 解析失败仍按真实故障抛出。
    """


@dataclass(slots=True)
class XjbIssueItem:
    """列表项（feed 阶段）：来自 data.json。"""

    article_id: str
    title: str
    url: str
    publish_date: str  # YYYY-MM-DD
    page_name: str
    introtitle: Optional[str] = None

    def publish_datetime(self) -> datetime:
        base = datetime.strptime(self.publish_date, "%Y-%m-%d")
        return base.replace(tzinfo=CHINA_TZ)


@dataclass(slots=True)
class XjbArticle:
    """正文（detail 阶段）。"""

    article_id: str
    title: str
    url: str
    publish_date: str
    content_markdown: str
    page_name: str
    introtitle: Optional[str]
    subtitle: Optional[str]

    def publish_datetime(self) -> datetime:
        base = datetime.strptime(self.publish_date, "%Y-%m-%d")
        return base.replace(tzinfo=CHINA_TZ)


def _env_float(name: str, default: float) -> float:
    value = os.getenv(name)
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _resolve_timeout(timeout: Optional[float]) -> float:
    return float(timeout) if timeout is not None else _env_float("XJB_TIMEOUT", DEFAULT_TIMEOUT)


def _resolve_delay(delay: Optional[float]) -> float:
    resolved = float(delay) if delay is not None else _env_float("XJB_DELAY", DEFAULT_DELAY)
    return max(0.0, resolved)


def resolve_base_url(base_url: Optional[str] = None) -> str:
    return (base_url or os.getenv("XJB_BASE_URL") or BASE_URL).strip().rstrip("/")


def _session() -> requests.Session:
    return build_session(DEFAULT_HEADERS)


def resolve_issue_date(value: Optional[str] = None) -> Optional[str]:
    """``XJB_DATE`` / 参数给定某期时返回 ``YYYYMMDD``；都为空返回 None（跟随首页抓最新一期）。"""

    raw = (value or os.getenv("XJB_DATE") or "").strip()
    if not raw:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        raw = raw.replace("-", "")
    if not re.fullmatch(r"\d{8}", raw):
        raise ValueError("XJB_DATE must use YYYYMMDD or YYYY-MM-DD format")
    datetime.strptime(raw, "%Y%m%d")
    return raw


def issue_root_url(issue_date: str, *, base_url: Optional[str] = None) -> str:
    """期次目录：``{base}/html/YYYY/YYYYMMDD/``。"""

    return f"{resolve_base_url(base_url)}/html/{issue_date[:4]}/{issue_date}/"


def parse_home_issue_date(html_text: str) -> str:
    """从首页 meta refresh（或兜底的同名链接）里解析最新一期日期 ``YYYYMMDD``。"""

    text = html_text or ""
    match = REFRESH_URL_PATTERN.search(text)
    target = match.group(1) if match else ""
    date_match = ISSUE_PATH_DATE_PATTERN.search(target) or ISSUE_PATH_DATE_PATTERN.search(text)
    if not date_match:
        raise RuntimeError("新京报电子报首页里没有找到最新一期的跳转地址")
    issue_date = date_match.group(2)
    datetime.strptime(issue_date, "%Y%m%d")
    return issue_date


def _get(session: requests.Session, url: str, *, timeout: float) -> requests.Response:
    response = session.get(url, timeout=timeout, allow_redirects=False)
    if response.status_code in REDIRECT_STATUSES or response.status_code == 404:
        return response
    response.raise_for_status()
    return response


def _clean_inline(value: Any) -> str:
    """去标签、折叠空白；两行标题（``<br/>``）用空格相连，上一行以标点结尾时直接相连。"""

    lines = BR_PATTERN.split(str(value or ""))
    text = ""
    for raw_line in lines:
        line = re.sub(r"\s+", " ", TAG_PATTERN.sub("", raw_line).replace("\xa0", " ")).strip()
        if not line:
            continue
        if text and not BREAK_JOIN_NO_SPACE.search(text):
            text += " "
        text += line
    return text


def _strip_brackets(value: str) -> str:
    """data.json 里的引题带全角括号：``（……）``。"""

    text = value.strip()
    if text.startswith("（") and text.endswith("）"):
        text = text[1:-1].strip()
    return text


def make_article_id(url: str) -> str:
    """站方长数字稿件 ID 优先（``xjb:2128147905242992642``），否则退化为文件名。"""

    raw = (url or "").strip()
    match = ARTICLE_ID_PATTERN.search(raw)
    if match:
        return f"{SOURCE_KEY}:{match.group(1)}"
    name = raw.rstrip("/").rsplit("/", 1)[-1]
    name = re.sub(r"\.s?html?$", "", name, flags=re.IGNORECASE)
    return f"{SOURCE_KEY}:{name or '/'}"


def _withdrawn_hrefs(page: dict[str, Any]) -> set[str]:
    hrefs: set[str] = set()
    for entry in page.get("withdrawList") or []:
        if isinstance(entry, str):
            hrefs.add(entry.strip())
        elif isinstance(entry, dict):
            href = entry.get("articleHref")
            if isinstance(href, str):
                hrefs.add(href.strip())
    return hrefs


def _is_teaser(article: dict[str, Any]) -> bool:
    content = _clean_inline(article.get("articleContent"))
    return bool(TEASER_PATTERN.fullmatch(content))


def parse_issue_data(
    data: Any,
    issue_date: str,
    *,
    base_url: Optional[str] = None,
) -> list[XjbIssueItem]:
    """把一期的 data.json 解析成稿件列表（跳过头版导读提示条与撤稿，按 ID 去重）。"""

    if not isinstance(data, list):
        raise RuntimeError("新京报电子报 data.json 不是版面数组")
    root = issue_root_url(issue_date, base_url=base_url)
    publish_date = datetime.strptime(issue_date, "%Y%m%d").strftime("%Y-%m-%d")
    items: list[XjbIssueItem] = []
    seen: set[str] = set()
    for page in data:
        if not isinstance(page, dict):
            continue
        page_no = str(page.get("pageNo") or "").strip()
        page_label = str(page.get("pageName") or "").strip()
        page_name = f"{page_no}版 {page_label}".strip() if page_no else page_label
        if not page_no:
            continue
        page_dir = f"{root}{issue_date}_{page_no}/"
        withdrawn = _withdrawn_hrefs(page)
        for article in page.get("onePageArticleList") or []:
            if not isinstance(article, dict):
                continue
            href = str(article.get("articleHref") or "").strip()
            if not href or href in withdrawn:
                continue
            if _is_teaser(article):
                continue
            url = urljoin(page_dir, href)
            article_id = make_article_id(url)
            if article_id in seen:
                continue
            seen.add(article_id)
            title = _clean_inline(article.get("mainTitle"))
            if not title:
                continue
            introtitle = _strip_brackets(_clean_inline(article.get("primersTitleFront"))) or None
            items.append(
                XjbIssueItem(
                    article_id=article_id,
                    title=title,
                    url=url,
                    publish_date=publish_date,
                    page_name=page_name,
                    introtitle=introtitle,
                )
            )
    return items


def list_issue_items(
    *,
    issue_date: Optional[str] = None,
    limit: Optional[int] = None,
    base_url: Optional[str] = None,
    timeout: Optional[float] = None,
    session: Optional[requests.Session] = None,
) -> list[XjbIssueItem]:
    timeout_s = _resolve_timeout(timeout)
    sess = session or _session()
    created_session = session is None
    try:
        date_value = resolve_issue_date(issue_date)
        if date_value is None:
            home_url = f"{resolve_base_url(base_url)}/"
            home = _get(sess, home_url, timeout=timeout_s)
            if home.status_code != 200:
                raise RuntimeError(f"新京报电子报首页返回 HTTP {home.status_code}")
            date_value = parse_home_issue_date(decode_response(home))
        data_url = f"{issue_root_url(date_value, base_url=base_url)}data.json"
        response = _get(sess, data_url, timeout=timeout_s)
        if response.status_code != 200:
            raise XjbIssueNotPublished(f"新京报 {date_value} 期尚未上线")
        try:
            data = response.json()
        except ValueError as exc:
            raise RuntimeError(f"新京报 {date_value} 期 data.json 无法解析：{data_url}") from exc
        items = parse_issue_data(data, date_value, base_url=base_url)
        if not items:
            raise RuntimeError(f"新京报 {date_value} 期未解析出稿件：{data_url}")
        if limit is not None and limit > 0:
            return items[:limit]
        return items
    finally:
        if created_session:
            sess.close()


def _merge_title_subtitle(title: str, subtitle: Optional[str]) -> str:
    """副题按原有连接符并入标题：冒号开头 →「主：副」，其余 →「主——副」。"""

    if not title or not subtitle:
        return title
    candidate = subtitle.strip()
    if SUBTITLE_COLON_PREFIX.match(candidate):
        joiner = "："
        body = SUBTITLE_COLON_PREFIX.sub("", candidate).strip()
    else:
        joiner = "——"
        body = SUBTITLE_DASH_PREFIX.sub("", candidate).strip()
    if not body:
        return title
    return f"{title}{joiner}{body}"


def _node_text(soup: BeautifulSoup, selector: str) -> str:
    node = soup.select_one(selector)
    if node is None:
        return ""
    return _clean_inline(node.decode_contents())


def parse_article(html_text: str, item: XjbIssueItem) -> XjbArticle:
    """解析正文页。找不到正文容器 → ``RuntimeError``；纯图片稿正文留空，不算失败。"""

    soup = BeautifulSoup(html_text or "", "html.parser")
    detail = soup.select_one(".article-detail")
    if detail is None:
        raise RuntimeError(f"Unable to find XJB article detail for {item.url}")
    introtitle = _node_text(detail, ".title-box h4") or item.introtitle or None
    main_title = _node_text(detail, ".title-box h1") or item.title
    subtitle = _node_text(detail, ".title-box h3") or None
    content = detail.select_one("div.content")
    if content is None:
        raise RuntimeError(f"Unable to find XJB article content for {item.url}")
    normalized_html = str(content).replace("&nbsp;", " ").replace("\xa0", " ")
    content_markdown = html_to_markdown(normalized_html)
    return XjbArticle(
        article_id=item.article_id,
        title=_merge_title_subtitle(main_title, subtitle),
        url=item.url,
        publish_date=item.publish_date,
        content_markdown=content_markdown,
        page_name=item.page_name,
        introtitle=introtitle,
        subtitle=subtitle,
    )


def fetch_article(
    item: XjbIssueItem,
    *,
    timeout: Optional[float] = None,
    session: Optional[requests.Session] = None,
) -> XjbArticle:
    timeout_s = _resolve_timeout(timeout)
    sess = session or _session()
    created_session = session is None
    try:
        response = _get(sess, item.url, timeout=timeout_s)
        if response.status_code != 200:
            raise RuntimeError(f"新京报正文页返回 HTTP {response.status_code}：{item.url}")
        return parse_article(decode_response(response), item)
    finally:
        if created_session:
            sess.close()


def crawl_issue(
    *,
    issue_date: Optional[str] = None,
    limit: Optional[int] = None,
    timeout: Optional[float] = None,
    delay: Optional[float] = None,
    base_url: Optional[str] = None,
) -> list[XjbArticle]:
    """手动排查用：抓一整期正文。"""

    timeout_s = _resolve_timeout(timeout)
    delay_s = _resolve_delay(delay)
    session = _session()
    try:
        items = list_issue_items(
            issue_date=issue_date,
            limit=limit,
            timeout=timeout_s,
            base_url=base_url,
            session=session,
        )
        articles: list[XjbArticle] = []
        for index, item in enumerate(items, start=1):
            articles.append(fetch_article(item, timeout=timeout_s, session=session))
            if delay_s and index < len(items):
                time.sleep(delay_s)
        return articles
    finally:
        session.close()


def _summary(page_name: str, introtitle: Optional[str]) -> Optional[str]:
    parts = [part for part in (page_name, introtitle) if part]
    return "｜".join(parts) if parts else None


def article_to_feed_row(item: XjbIssueItem, *, fetched_at: datetime) -> Dict[str, Any]:
    publish_dt = item.publish_datetime()
    publish_ts = int(publish_dt.astimezone(timezone.utc).timestamp())
    return {
        "token": None,
        "profile_url": None,
        "article_id": item.article_id,
        "title": item.title,
        "source": SOURCE_NAME,
        "publish_time": publish_ts,
        "publish_time_iso": publish_dt,
        "url": item.url,
        "summary": _summary(item.page_name, item.introtitle),
        "comment_count": None,
        "digg_count": None,
        "fetched_at": fetched_at,
    }


def article_to_detail_row(article: XjbArticle, *, detail_fetched_at: datetime) -> Dict[str, Any]:
    publish_dt = article.publish_datetime()
    publish_ts = int(publish_dt.astimezone(timezone.utc).timestamp())
    return {
        "token": None,
        "profile_url": None,
        "article_id": article.article_id,
        "title": article.title,
        "source": SOURCE_NAME,
        "publish_time": publish_ts,
        "publish_time_iso": publish_dt,
        "url": article.url,
        "summary": _summary(article.page_name, article.introtitle),
        "comment_count": None,
        "digg_count": None,
        "content_markdown": article.content_markdown,
        "detail_fetched_at": detail_fetched_at,
    }


__all__ = [
    "BASE_URL",
    "CHINA_TZ",
    "DEFAULT_DELAY",
    "DEFAULT_TIMEOUT",
    "SOURCE_KEY",
    "SOURCE_NAME",
    "XjbArticle",
    "XjbIssueItem",
    "XjbIssueNotPublished",
    "article_to_detail_row",
    "article_to_feed_row",
    "crawl_issue",
    "fetch_article",
    "issue_root_url",
    "list_issue_items",
    "make_article_id",
    "parse_article",
    "parse_home_issue_date",
    "parse_issue_data",
    "resolve_base_url",
    "resolve_issue_date",
]
