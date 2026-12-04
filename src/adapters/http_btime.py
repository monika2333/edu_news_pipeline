from __future__ import annotations

import html
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup, Tag

from src.adapters import asr_sensevoice
from src.adapters.http_common import build_session, decode_response, html_to_markdown as common_html_to_markdown
from src.adapters.http_linked_page_rows import build_detail_update as build_linked_detail_update
from src.adapters.http_linked_page_rows import feed_item_to_row as linked_feed_item_to_row

LIST_API_URL = "https://record.btime.com/getNews"
PROFILE_BASE_URL = "https://record.btime.com/show"
ITEM_BASE_URL = "https://item.btime.com/"
# BTV 电视栏目（如「北京您早」「北京新闻」）：栏目页给出 list_id 前缀，
# 按天的片段列表走 infoFlow 接口，单条视频的 MP4 地址走 video/play 接口。
BTV_COLUMN_BASE_URL = "https://www.btime.com/btv/"
BTV_IDENTIFIER_PREFIX = "btv:"
INFOFLOW_API_URL = "https://pc.api.btime.com/btimeweb/infoFlow"
VIDEO_PLAY_API_URL = "https://app.api.btime.com/video/play"
BTV_INFOFLOW_COUNT = 100
BTV_LIST_DAYS = 2
# 每个栏目每轮最多取多少条新片段（每条要下载视频并转写，约半分钟）。
# 列表按发布时间倒序，没取到的较早片段下一轮接着取，首爬不会一轮压垮整点任务。
BTV_DEFAULT_MAX_ITEMS_PER_RUN = 30
VIDEO_NEWS_TYPE = 3
SOURCE_NAME = "北京时间"
ARTICLE_ID_PREFIX = "btime:"
# 视频稿正文由语音转写补齐，转写段落前插这一行，让编辑和下游都能认出哪段不是原文。
TRANSCRIPT_MARKER = "【视频转写】"
CHINA_TZ = timezone(timedelta(hours=8))
LOGGER = logging.getLogger(__name__)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36"
)


@dataclass(frozen=True)
class UidEntry:
    uid: str
    profile_url: str
    raw_source: str


@dataclass
class FeedItemLike:
    title: str
    url: str
    section: Optional[str]
    publish_time_iso: Optional[str]
    raw: dict[str, Any]
    gid: str


def _session() -> requests.Session:
    return build_session(
        {
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "User-Agent": USER_AGENT,
        }
    )


def profile_url(uid: str) -> str:
    return f"{PROFILE_BASE_URL}?uid={uid}"


def parse_uid(raw: str) -> str:
    value = (raw or "").strip().lstrip("\ufeff")
    if not value:
        raise ValueError("Empty Btime uid")
    if re.match(r"^https?://", value, re.IGNORECASE):
        query = parse_qs(urlsplit(value).query)
        value = str((query.get("uid") or [""])[0]).strip()
    if not re.fullmatch(r"\d+", value):
        raise ValueError(f"Unable to derive Btime uid from: {raw}")
    return value


def btv_column_url(code: str) -> str:
    return f"{BTV_COLUMN_BASE_URL}{code}"


def parse_btv_column(raw: str) -> Optional[str]:
    """Return the BTV column code for ``www.btime.com/btv/<code>`` input, else None."""

    value = (raw or "").strip().lstrip("\ufeff")
    if value.startswith(BTV_IDENTIFIER_PREFIX):
        value = btv_column_url(value[len(BTV_IDENTIFIER_PREFIX) :])
    if not re.match(r"^(https?:)?//", value, re.IGNORECASE):
        if not value.lower().startswith("www.btime.com/"):
            return None
        value = f"https://{value}"
    parsed = urlsplit(value if not value.startswith("//") else f"https:{value}")
    if (parsed.hostname or "").lower() not in {"www.btime.com", "btime.com"}:
        return None
    match = re.fullmatch(r"/btv/([A-Za-z0-9_]+)/?", parsed.path or "")
    return match.group(1) if match else None


def is_btv_identifier(uid: str) -> bool:
    return (uid or "").startswith(BTV_IDENTIFIER_PREFIX)


def parse_uid_input(raw: str) -> UidEntry:
    cleaned = (raw or "").strip().lstrip("\ufeff")
    if not cleaned:
        raise ValueError("Empty Btime uid")
    column_code = parse_btv_column(cleaned)
    if column_code:
        return UidEntry(
            uid=f"{BTV_IDENTIFIER_PREFIX}{column_code}",
            profile_url=btv_column_url(column_code),
            raw_source=cleaned,
        )
    uid = parse_uid(cleaned)
    return UidEntry(
        uid=uid,
        profile_url=(
            cleaned
            if re.match(r"^https?://", cleaned, re.IGNORECASE)
            else profile_url(uid)
        ),
        raw_source=cleaned,
    )


def _build_list_params(uid: str) -> dict[str, Any]:
    return {
        "tab": "all",
        "pageRow": 10,
        "uid": uid,
        # This must stay 1: refresh=0 silently returns the account's 2020 archive.
        "refresh": 1,
        "target": "v4",
        "offset": 0,
        "refresh_type": 1,
        "req_count": 1,
        "page": 1,
    }


def normalize_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    if raw.startswith("//"):
        raw = f"https:{raw}"
    resolved = urljoin(ITEM_BASE_URL, raw)
    parsed = urlsplit(resolved)
    scheme = "https" if (parsed.hostname or "").lower().endswith("btime.com") else parsed.scheme.lower()
    return urlunsplit((scheme, parsed.netloc.lower(), parsed.path, "", ""))


def make_article_id(value: str) -> str:
    cleaned = (value or "").strip()
    if re.match(r"^https?://|^//", cleaned, re.IGNORECASE):
        cleaned = urlsplit(normalize_url(cleaned)).path.rstrip("/").rsplit("/", 1)[-1]
    cleaned = cleaned.strip().strip("/")
    if not cleaned:
        raise ValueError("Empty Btime article id")
    return f"{ARTICLE_ID_PREFIX}{cleaned}"


def _publish_time_iso(value: Any) -> Optional[str]:
    try:
        return datetime.fromtimestamp(int(value), tz=CHINA_TZ).isoformat()
    except (OSError, TypeError, ValueError):
        return None


def _parse_feed_payload(
    payload: dict[str, Any],
    *,
    existing_ids: Optional[set[str]] = None,
) -> list[FeedItemLike]:
    code = payload.get("code")
    if code not in (None, 0):
        raise RuntimeError(f"Btime list API error {code}: {payload.get('message') or 'unknown error'}")
    container = payload.get("data") or {}
    rows = container.get("data") if isinstance(container, dict) else None
    if not isinstance(rows, list):
        return []
    return _rows_to_items(rows, existing_ids=existing_ids)


def _rows_to_items(
    rows: list[Any],
    *,
    existing_ids: Optional[set[str]] = None,
) -> list[FeedItemLike]:
    items: list[FeedItemLike] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        data = row.get("data") or {}
        if not isinstance(data, dict):
            continue
        gid = str(row.get("gid") or "").strip()
        title = str(data.get("title") or "").strip()
        url = normalize_url(str(row.get("open_url") or row.get("url") or ""))
        if not (gid and title and url):
            continue
        article_id = make_article_id(gid)
        if article_id in seen or (existing_ids is not None and article_id in existing_ids):
            continue
        seen.add(article_id)
        items.append(
            FeedItemLike(
                title=title,
                url=url,
                section=SOURCE_NAME,
                publish_time_iso=_publish_time_iso(data.get("pdate")),
                raw=row,
                gid=gid,
            )
        )
    return items


def _parse_infoflow_payload(
    payload: dict[str, Any],
    *,
    existing_ids: Optional[set[str]] = None,
) -> list[FeedItemLike]:
    errno = payload.get("errno")
    if errno not in (None, 0):
        raise RuntimeError(f"Btime infoFlow error {errno}: {payload.get('msg') or 'unknown error'}")
    container = payload.get("data") or {}
    rows = container.get("list") if isinstance(container, dict) else None
    if not isinstance(rows, list):
        return []
    return _rows_to_items(rows, existing_ids=existing_ids)


_COLUMN_LIST_PATTERN = re.compile(r'"jcpd"\s*:\s*"btv_([0-9a-f]{16,64})_wonderful"')


def _parse_column_hash(html_text: str) -> str:
    match = _COLUMN_LIST_PATTERN.search(html_text or "")
    if not match:
        raise RuntimeError("Btime column page has no clip list id (columnData.jcpd)")
    return match.group(1)


def _btv_day_list_ids(column_hash: str, now: datetime) -> list[str]:
    local = now.astimezone(CHINA_TZ)
    return [
        f"btv_{column_hash}_s0_{day:%Y}_{day:%m%d}"
        for day in (local - timedelta(days=offset) for offset in range(BTV_LIST_DAYS))
    ]


def _btv_max_items_per_run() -> int:
    raw = (os.getenv("BTIME_BTV_MAX_ITEMS_PER_RUN") or "").strip()
    try:
        value = int(raw) if raw else BTV_DEFAULT_MAX_ITEMS_PER_RUN
    except ValueError:
        value = BTV_DEFAULT_MAX_ITEMS_PER_RUN
    return max(1, value)


def _list_btv_column(
    session: requests.Session,
    entry: UidEntry,
    *,
    existing_ids: set[str],
    now: datetime,
) -> list[FeedItemLike]:
    page = session.get(entry.profile_url, timeout=15)
    page.raise_for_status()
    column_hash = _parse_column_hash(decode_response(page))
    # 栏目每天一次性上线几十条片段（北京您早约 60 条），只取「精彩片段」首包会漏稿，
    # 所以按天取今天和昨天的完整列表，靠 existing_ids 去重。
    items: list[FeedItemLike] = []
    cap = _btv_max_items_per_run()
    for list_id in _btv_day_list_ids(column_hash, now):
        if len(items) >= cap:
            break
        response = session.get(
            INFOFLOW_API_URL,
            params={"list_id": list_id, "refresh": 1, "count": BTV_INFOFLOW_COUNT},
            headers={"Referer": entry.profile_url},
            timeout=15,
        )
        response.raise_for_status()
        batch = _parse_infoflow_payload(response.json(), existing_ids=existing_ids)
        for item in batch[: cap - len(items)]:
            existing_ids.add(make_article_id(item.gid))
            items.append(item)
    return items


def list_items(
    entries: list[UidEntry],
    limit: Optional[int] = None,
    pages: Optional[int] = None,
    *,
    existing_ids: Optional[set[str]] = None,
) -> list[FeedItemLike]:
    del pages  # Next-page parameter changes are unconfirmed, so only the verified first packet is fetched.
    if limit is not None and limit <= 0:
        return []

    session = _session()
    items: list[FeedItemLike] = []
    known_ids = set(existing_ids or set())
    now = datetime.now(CHINA_TZ)
    for entry in entries:
        if is_btv_identifier(entry.uid):
            for item in _list_btv_column(session, entry, existing_ids=known_ids, now=now):
                items.append(item)
                if limit is not None and len(items) >= limit:
                    return items
            continue
        response = session.get(
            LIST_API_URL,
            params=_build_list_params(entry.uid),
            headers={"Referer": entry.profile_url},
            timeout=15,
        )
        response.raise_for_status()
        batch = _parse_feed_payload(response.json(), existing_ids=known_ids)
        for item in batch:
            items.append(item)
            known_ids.add(make_article_id(item.gid))
            if limit is not None and len(items) >= limit:
                return items
    return items


def html_to_markdown(html_str: str) -> str:
    return common_html_to_markdown(html_str, extra_unwanted="iframe")


def _clean_content_node(content_node: Tag) -> Tag:
    clone = BeautifulSoup(str(content_node), "html.parser")
    cleaned = clone.find()
    if not isinstance(cleaned, Tag):
        return content_node
    noise_selectors = (
        "script, style, noscript, iframe, .share, .share-box, .recommend, .related, "
        ".advertisement, .ad, .comment, .comments, .toolbar, .editor, .copyright"
    )
    for unwanted in cleaned.select(noise_selectors):
        unwanted.decompose()
    return cleaned


def _strip_title_suffix(title: str) -> str:
    return re.sub(r"\s*[_|\-]\s*北京时间\s*$", "", title or "").strip()


# 视频稿（news_type=3）的可见 article 节点只含「标题复读」的 SEO 样板，
# 真正文只存在于页面内嵌的 topic_data JSON 里；图文稿（news_type=1）
# 两者都有正文。因此提取顺序固定为：topic_data 优先，HTML 节点兜底。
_TOPIC_DATA_PATTERN = re.compile(r"(?<![A-Za-z0-9_])topic_data\s*:\s*\{")


def _match_braced_json_object(html_text: str, open_brace_index: int) -> Optional[str]:
    depth = 0
    in_string = False
    escaped = False
    for index in range(open_brace_index, len(html_text)):
        char = html_text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return html_text[open_brace_index : index + 1]
    return None


def _parse_topic_data(html_text: str) -> Optional[dict[str, Any]]:
    for match in _TOPIC_DATA_PATTERN.finditer(html_text):
        blob = _match_braced_json_object(html_text, match.end() - 1)
        if blob is None:
            continue
        try:
            payload = json.loads(blob)
        except ValueError:
            continue
        if isinstance(payload, dict):
            return payload
    return None


def _longest_embedded_txt(payload: dict[str, Any]) -> str:
    best = ""
    stack: list[Any] = [payload]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            parts = node.get("content")
            if isinstance(parts, list):
                paragraphs = [
                    str(part.get("value") or "").strip()
                    for part in parts
                    if isinstance(part, dict) and part.get("type") == "txt"
                ]
                joined = "\n".join(paragraph for paragraph in paragraphs if paragraph)
                if len(joined) > len(best):
                    best = joined
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return best


def _embedded_content_html(html_text: str) -> str:
    payload = _parse_topic_data(html_text)
    if payload is None:
        return ""
    plain = _longest_embedded_txt(payload)
    if not plain:
        return ""
    return "".join(f"<p>{html.escape(paragraph)}</p>" for paragraph in plain.split("\n"))


_PAGE_DATA_PATTERN = re.compile(r"(?<![A-Za-z0-9_])page_data\s*:\s*\{")


def _parse_page_data(html_text: str) -> Optional[dict[str, Any]]:
    for match in _PAGE_DATA_PATTERN.finditer(html_text or ""):
        blob = _match_braced_json_object(html_text, match.end() - 1)
        if blob is None:
            continue
        try:
            payload = json.loads(blob)
        except ValueError:
            continue
        if isinstance(payload, dict):
            return payload
    return None


def _video_info(html_text: str) -> Optional[dict[str, Any]]:
    """Return ``{"gid", "length"}`` when the page is a video item, else None."""

    page_data = _parse_page_data(html_text)
    if not page_data:
        return None
    try:
        news_type = int(page_data.get("news_type") or 0)
    except (TypeError, ValueError):
        news_type = 0
    if news_type != VIDEO_NEWS_TYPE and page_data.get("type") != "video":
        return None
    gid = str(page_data.get("gid") or "").strip()
    if not gid:
        return None
    try:
        length = int(page_data.get("video_length") or 0)
    except (TypeError, ValueError):
        length = 0
    return {"gid": gid, "length": length}


def _video_stream_url(session: requests.Session, gid: str) -> str:
    response = session.get(
        VIDEO_PLAY_API_URL,
        params={"os_type": "h5", "id": gid},
        timeout=15,
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("errno") not in (None, 0):
        raise RuntimeError(f"Btime video/play error {payload.get('errno')}")
    data = payload.get("data") or {}
    streams = data.get("video_stream") if isinstance(data, dict) else None
    for stream in streams if isinstance(streams, list) else []:
        url = str((stream or {}).get("stream_url") or "").strip()
        if url:
            # 接口给 http 地址；同一地址 https 可用，且部分网络环境只放行 https。
            return re.sub(r"^http://", "https://", url, flags=re.IGNORECASE)
    raise RuntimeError("Btime video/play returned no stream")


def _transcribe_video(session: requests.Session, info: dict[str, Any]) -> str:
    """Return the video's transcript, or "" when ASR is unavailable or fails."""

    transcriber = asr_sensevoice.get_transcriber()
    if transcriber is None:
        return ""
    length = int(info.get("length") or 0)
    if length and length > transcriber.max_seconds:
        LOGGER.info(
            "Btime video %s is %ss long (> %ss); skipped transcription.",
            info["gid"],
            length,
            transcriber.max_seconds,
        )
        return ""
    try:
        stream_url = _video_stream_url(session, info["gid"])
        return transcriber.transcribe_url(stream_url, session=session)
    except Exception as exc:
        # 转写失败不让整条详情失败：失败的详情不会被重抓，保留页面文字至少还能入库。
        LOGGER.warning("Btime video %s transcription failed: %s", info["gid"], exc)
        return ""


def _append_transcript(content_html: str, transcript: str) -> str:
    paragraphs = asr_sensevoice.format_paragraphs(transcript)
    if not paragraphs:
        return content_html
    transcript_html = "".join(f"<p>{html.escape(paragraph)}</p>" for paragraph in paragraphs)
    # 编辑需要一眼看出哪一段不是原文而是机器转写，所以单独占一行加标记。
    return f"{content_html}<p>{TRANSCRIPT_MARKER}</p>{transcript_html}"


def _parse_detail_html(html_text: str, url: str) -> dict[str, Any]:
    soup = BeautifulSoup(html_text or "", "html.parser")
    title_node = soup.select_one(".article_content > h1, h1")
    title = title_node.get_text(" ", strip=True) if title_node else ""
    if not title and soup.title:
        title = soup.title.get_text(" ", strip=True)

    content_html = _embedded_content_html(html_text or "")
    if not content_html:
        content_node = None
        for selector in (
            ".seo_aritcle_content .article_content > article",
            ".article_content > article",
            ".article_content > .aritcle.content",
            "article",
        ):
            content_node = soup.select_one(selector)
            if content_node is not None:
                break
        if isinstance(content_node, Tag):
            cleaned = _clean_content_node(content_node)
            content_html = cleaned.decode_contents()

    # Short or empty bodies are valid for video posts and must not be reported as crawl failures.
    return {
        "title": _strip_title_suffix(title) or None,
        "source": SOURCE_NAME,
        "publish_time": None,
        "publish_time_iso": None,
        "url": normalize_url(url),
        "content": content_html,
        "content_markdown": html_to_markdown(content_html) if content_html else "",
    }


def fetch_detail(url: str) -> dict[str, Any]:
    session = _session()
    response = session.get(normalize_url(url), timeout=15)
    response.raise_for_status()
    html_text = decode_response(response)
    data = _parse_detail_html(html_text, url)
    video = _video_info(html_text)
    if video is not None:
        # 视频稿页面只有标题/简介，正文靠语音转写补齐，接在页面已有文字之后。
        transcript = _transcribe_video(session, video)
        if transcript:
            # 只保留 topic_data 里的真正文；HTML 兜底节点对视频稿只是标题复读。
            content_html = _append_transcript(_embedded_content_html(html_text), transcript)
            data["content"] = content_html
            data["content_markdown"] = html_to_markdown(content_html)
    return data


def feed_item_to_row(
    item: FeedItemLike,
    article_id: str,
    *,
    fetched_at: datetime,
) -> dict[str, Any]:
    source_item = FeedItemLike(
        title=item.title,
        url=item.url,
        section=SOURCE_NAME,
        publish_time_iso=item.publish_time_iso,
        raw=item.raw,
        gid=item.gid,
    )
    return linked_feed_item_to_row(source_item, article_id, fetched_at=fetched_at)


def build_detail_update(
    item: FeedItemLike,
    article_id: str,
    data: dict[str, Any],
    *,
    detail_fetched_at: datetime,
) -> dict[str, Any]:
    return build_linked_detail_update(
        item,
        article_id,
        {**data, "source": SOURCE_NAME},
        detail_fetched_at=detail_fetched_at,
        default_source=SOURCE_NAME,
        render_content=html_to_markdown,
    )


__all__ = [
    "FeedItemLike",
    "UidEntry",
    "build_detail_update",
    "btv_column_url",
    "is_btv_identifier",
    "parse_btv_column",
    "feed_item_to_row",
    "fetch_detail",
    "html_to_markdown",
    "list_items",
    "make_article_id",
    "normalize_url",
    "parse_uid",
    "parse_uid_input",
]
