#!/usr/bin/env python3
"""Scrape Toutiao authors listed in a file and fetch article contents."""

from __future__ import annotations

import asyncio
import html
import json
import time

import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from playwright.async_api import async_playwright

INFO_ENDPOINT = "https://m.toutiao.com/i{article_id}/info/"
PROFILE_URL_TEMPLATE = "https://www.toutiao.com/c/user/token/{token}/"
DEFAULT_LIMIT = 100
# 主页名称解析的整段预算（浏览器启动 + 打开主页 + 首页 feed）。
# 头条反爬要求真实浏览器上下文，纯 HTTP 主页是空壳、feed 接口返回非 JSON，
# 只有这条与抓取流程同款的 Playwright 路径可用。
PROFILE_NAME_TIMEOUT_SECONDS = 20.0
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36"
)
NAVIGATION_MAX_ATTEMPTS = 3
INFO_MAX_ATTEMPTS = 3
RETRY_BASE_DELAY_SECONDS = 1.5
VIDEO_PLACEHOLDER = "视频加载中..."
_VIDEO_CAPTION_HEADLINE = re.compile(
    r"^(?P<lead>(?:\s*#[^\s#【】]+)*\s*)【(?P<title>[^【】]+)】(?P<rest>.*)$",
    re.S,
)

def _backoff_delay(attempt: int) -> float:
    return RETRY_BASE_DELAY_SECONDS * (2 ** max(0, attempt - 1))
TOKEN_PATTERN = re.compile(r"/token/([^/?#]+)/?")
ARTICLE_ID_PATTERN = re.compile(r"(\d{16,20})")
FETCH_FEED_JS = """
    async ({ token, max_behot_time }) => {
        const params = new URLSearchParams({
            category: 'profile_all',
            token,
            max_behot_time: String(max_behot_time),
            entrance_gid: '',
            aid: '24',
            app_name: 'toutiao_web',
        });
        const response = await fetch('https://www.toutiao.com/api/pc/list/user/feed?' + params.toString(), {
            credentials: 'include'
        });
        if (!response.ok) {
            throw new Error(`Request failed with status ${response.status}`);
        }
        return await response.json();
    }
"""

@dataclass
class FeedItem:
    token: str
    profile_url: str
    title: str
    summary: str
    source: str
    publish_time: Optional[int]
    publish_time_iso: Optional[str]
    article_url: str
    comment_count: int
    digg_count: int
    raw: Dict[str, Any]

    @classmethod
    def from_raw(cls, token: str, profile_url: str, item: Dict[str, Any]) -> "FeedItem":
        publish_time = item.get("publish_time")
        ts: Optional[int] = None
        iso: Optional[str] = None
        if publish_time:
            try:
                ts = int(publish_time)
            except (TypeError, ValueError):
                ts = None
        if ts:
            try:
                iso = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().isoformat()
            except Exception:
                iso = None
        article_url = item.get("display_url") or item.get("article_url") or ""
        return cls(
            token=token,
            profile_url=profile_url,
            title=(item.get("title") or "").strip(),
            summary=(item.get("abstract") or "").strip(),
            source=(item.get("source") or item.get("media_name") or "").strip(),
            publish_time=ts,
            publish_time_iso=iso,
            article_url=article_url,
            comment_count=int(item.get("comment_count") or 0),
            digg_count=int(item.get("digg_count") or 0),
            raw=item,
        )


@dataclass(frozen=True)
class FeedEntry:
    token: str
    profile_url: str
    first_run_limit: Optional[int] = None


def extract_token_from_url(url: str) -> str:
    match = TOKEN_PATTERN.search(url)
    if not match:
        raise ValueError(f"Could not extract token from: {url}")
    return match.group(1)

def parse_author_input(raw: str) -> Tuple[str, str]:
    cleaned = (raw or "").strip()
    if not cleaned:
        raise ValueError("Empty Toutiao author")
    if cleaned.startswith("http"):
        token = extract_token_from_url(cleaned)
        profile_url = cleaned if cleaned.endswith("/") else f"{cleaned}/"
    else:
        token = cleaned
        profile_url = PROFILE_URL_TEMPLATE.format(token=token)
    return token, profile_url

def resolve_short_url(url: str, timeout: int = 15) -> str:
    try:
        req = Request(url, headers={"User-Agent": USER_AGENT})
        with urlopen(req, timeout=timeout) as resp:
            return resp.geturl()
    except Exception:
        return url

def extract_article_id(value: str) -> str:
    s = (value or "").strip()
    if not s:
        raise ValueError("Empty input")
    if re.fullmatch(r"\d{16,20}", s):
        return s
    if "m.toutiao.com/is/" in s:
        s = resolve_short_url(s)
    try:
        parsed = urlparse(s)
        path = parsed.path or ""
        match = re.search(r"/(?:a|article|i)(\d{16,20})", path)
        if match:
            return match.group(1)
    except Exception:
        pass
    match = ARTICLE_ID_PATTERN.search(s)
    if match:
        return match.group(1)
    raise ValueError(f"Could not extract article_id from: {value}")


def _fetch_info_response(article_id: str, timeout: int = 15, lang: Optional[str] = None) -> bytes:
    url = INFO_ENDPOINT.format(article_id=article_id)
    headers = {"User-Agent": USER_AGENT}
    if lang:
        headers["Accept-Language"] = lang

    attempt = 1
    while True:
        req = Request(url, headers=headers)
        try:
            with urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except HTTPError as exc:
            runtime_error = RuntimeError(f"HTTP error {exc.code}: {exc.reason}")
            source_exc = exc
        except URLError as exc:
            runtime_error = RuntimeError(f"Network error: {exc.reason}")
            source_exc = exc
        if attempt >= INFO_MAX_ATTEMPTS:
            raise runtime_error from source_exc
        wait_seconds = _backoff_delay(attempt)
        print(f"[warn] Toutiao info fetch failed for {article_id} (attempt {attempt}/{INFO_MAX_ATTEMPTS}): {runtime_error}; retrying in {wait_seconds:.1f}s", file=sys.stderr)
        time.sleep(wait_seconds)
        attempt += 1
        continue


def _parse_info_response(payload: bytes) -> Dict[str, Any]:
    try:
        data = json.loads(payload.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise RuntimeError("Failed to parse JSON from Toutiao info endpoint") from exc
    if not data.get("success"):
        raise RuntimeError("Toutiao info API responded with success=false")
    return data.get("data") or {}


def fetch_info(article_id: str, timeout: int = 15, lang: Optional[str] = None) -> Dict[str, Any]:
    payload = _fetch_info_response(article_id, timeout, lang)
    return _parse_info_response(payload)


def html_to_text(html_str: str) -> str:
    text = html.unescape(html_str or "")
    text = re.sub(r"<(?:/)?p[^>]*>", "\n\n", text, flags=re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text

def html_to_markdown(html_str: str) -> str:
    return html_to_text(html_str)

def to_iso(ts: Optional[int]) -> Optional[str]:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().isoformat()
    except Exception:
        return None

async def _goto_with_retries(page, url: str, *, max_attempts: int = NAVIGATION_MAX_ATTEMPTS) -> None:
    attempt = 1
    while True:
        try:
            await page.goto(url)
            return
        except Exception as exc:
            if attempt >= max_attempts:
                raise
            wait_seconds = _backoff_delay(attempt)
            print(f"[warn] Page.goto failed for {url} (attempt {attempt}/{max_attempts}): {exc}; retrying in {wait_seconds:.1f}s", file=sys.stderr)
            await asyncio.sleep(wait_seconds)
            attempt += 1

def parse_iso_datetime(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        if value.endswith("Z"):
            try:
                return datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
        return None


async def _fetch_feed_page_payload(page, token: str, max_behot_time: str) -> Dict[str, Any]:
    try:
        return await page.evaluate(FETCH_FEED_JS, {"token": token, "max_behot_time": max_behot_time})
    except Exception as exc:
        print(f"[warn] Failed to fetch feed page for token {token}: {exc}", file=sys.stderr)
        return {}


def _parse_feed_payload(
    payload: Dict[str, Any], 
    token: str, 
    profile_url: str,
    limit: Optional[int],
    collected_count: int,
    existing_ids: Optional[Set[str]],
    consecutive_stop: int,
    consecutive_hits: int
) -> Tuple[List[FeedItem], bool, bool, str, int]:
    new_items: List[FeedItem] = []
    reached_existing = False
    
    for raw in payload.get("data", []):
        if not raw.get("title"):
            continue
        item = FeedItem.from_raw(token, profile_url, raw)
        article_id = try_resolve_article_id_from_feed(item) if existing_ids is not None else None
        if article_id and existing_ids is not None and article_id in existing_ids:
            if consecutive_stop == 0:
                continue
            consecutive_hits += 1
            if consecutive_hits >= consecutive_stop:
                reached_existing = True
                break
            continue
        else:
            consecutive_hits = 0
            
        new_items.append(item)
        if limit is not None and (collected_count + len(new_items)) >= limit:
            break
            
    has_more = bool(payload.get("has_more"))
    next_max_behot = str(payload.get("next", {}).get("max_behot_time") or "0")
    
    return new_items, reached_existing, has_more, next_max_behot, consecutive_hits


async def _collect_feed_from_page(
    page,
    token: str,
    profile_url: str,
    limit: Optional[int],
    existing_ids: Optional[Set[str]],
    *,
    first_page_only: bool = False,
) -> Tuple[List[FeedItem], bool]:
    if limit == 0:
        return [], False
    collected: List[FeedItem] = []
    try:
        consecutive_stop = int(os.getenv("TOUTIAO_EXISTING_CONSECUTIVE_STOP", "5"))
    except Exception:
        consecutive_stop = 5
    if consecutive_stop < 0:
        consecutive_stop = 0
    consecutive_hits = 0
    max_behot_time = "0"
    reached_existing = False
    
    for _ in range(200):
        payload = await _fetch_feed_page_payload(page, token, max_behot_time)
        if not payload:
            break
            
        new_items, reached_existing, has_more, next_max_behot, consecutive_hits = _parse_feed_payload(
            payload, token, profile_url, limit, len(collected), existing_ids, consecutive_stop, consecutive_hits
        )
        collected.extend(new_items)

        if first_page_only:
            break

        if reached_existing:
            break
        if limit is not None and len(collected) >= limit:
            break
        if not has_more:
            break
        
        max_behot_time = next_max_behot
        if max_behot_time in {"0", "None", ""}:
            break
            
    if limit is not None:
        collected = collected[:limit]
    return collected, reached_existing

async def fetch_feed_items(
    entries: Sequence[FeedEntry],
    limit: Optional[int],
    show_browser: bool,
    existing_ids: Optional[Set[str]],
) -> List[FeedItem]:
    all_items: List[FeedItem] = []
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=not show_browser)
        context = await browser.new_context(
            user_agent=USER_AGENT,
            locale="zh-CN",
            ignore_https_errors=True,
        )
        for entry in entries:
            if limit is not None and len(all_items) >= limit:
                break
            remaining: Optional[int]
            if limit is None:
                remaining = None
            else:
                remaining = max(limit - len(all_items), 0)
            entry_limit = remaining
            if entry.first_run_limit is not None:
                entry_limit = (
                    entry.first_run_limit
                    if entry_limit is None
                    else min(entry_limit, entry.first_run_limit)
                )
            page = await context.new_page()
            print(f"[info] Collecting feed for {entry.profile_url}", file=sys.stderr)
            await _goto_with_retries(page, entry.profile_url)
            await page.wait_for_selector("body")
            items, reached_existing = await _collect_feed_from_page(
                page,
                entry.token,
                entry.profile_url,
                entry_limit,
                existing_ids,
                first_page_only=entry.first_run_limit is not None,
            )
            all_items.extend(items)
            await page.close()
        await browser.close()
    if limit is not None:
        return all_items[:limit]
    return all_items

def _profile_display_name_from_feed(payload: Dict[str, Any]) -> Optional[str]:
    for raw in (payload or {}).get("data") or []:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("source") or raw.get("media_name") or "").strip()
        if name:
            return name
    return None


async def _fetch_profile_display_name(
    token: str,
    profile_url: str,
    *,
    timeout_seconds: float,
) -> Optional[str]:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            context = await browser.new_context(
                user_agent=USER_AGENT,
                locale="zh-CN",
                ignore_https_errors=True,
            )
            page = await context.new_page()
            await page.goto(profile_url, timeout=timeout_seconds * 1000)
            await page.wait_for_selector("body")
            payload = await _fetch_feed_page_payload(page, token, "0")
        finally:
            await browser.close()
    return _profile_display_name_from_feed(payload)


def fetch_profile_display_name(
    token: str,
    profile_url: str,
    *,
    timeout_seconds: float = PROFILE_NAME_TIMEOUT_SECONDS,
) -> Optional[str]:
    """Fetch the author display name from the profile's first feed page.

    Reuses the crawl flow's in-page feed transport (headless browser) because
    plain HTTP gets an empty shell page from the profile and a non-JSON
    anti-bot response from the feed API. Returns None when the feed carries
    no usable name; raises TimeoutError on budget exhaustion.
    """
    return asyncio.run(
        asyncio.wait_for(
            _fetch_profile_display_name(
                token,
                profile_url,
                timeout_seconds=timeout_seconds,
            ),
            timeout=timeout_seconds,
        )
    )


def try_resolve_article_id_from_feed(item: FeedItem) -> Optional[str]:
    candidates = [item.article_url, str(item.raw.get("group_id") or ""), str(item.raw.get("item_id") or "")]
    for candidate in candidates:
        if not candidate:
            continue
        try:
            return extract_article_id(candidate)
        except Exception:
            continue
    return None

def resolve_article_id_from_feed(item: FeedItem) -> str:
    article_id = try_resolve_article_id_from_feed(item)
    if article_id is None:
        raise ValueError(f"Could not resolve article_id for feed item: {item.title}")
    return article_id

def feed_item_to_row(item: FeedItem, article_id: str, *, fetched_at: datetime) -> Dict[str, Any]:
    """Convert a feed item into a minimal row for feed upserts."""
    return {
        'token': item.token,
        'profile_url': item.profile_url,
        'article_id': article_id,
        'title': item.title,
        'source': item.source,
        'publish_time': item.publish_time,
        'publish_time_iso': parse_iso_datetime(item.publish_time_iso),
        'url': item.article_url,
        'summary': item.summary,
        'comment_count': item.comment_count,
        'digg_count': item.digg_count,
        'fetched_at': fetched_at,
    }


def split_video_caption(caption: str) -> Optional[Tuple[str, str]]:
    """Split an explicit ``[#tags]【headline】body`` video caption.

    Toutiao video details carry no text body (``content`` only renders as
    ``VIDEO_PLACEHOLDER``); the caption in ``title`` is all the text there is.
    Some captions mark their headline with 【...】 at the start (allowing leading
    hashtags). Only those can be split without guessing; return None otherwise
    so the caller can keep the original title intact.
    """

    text = (caption or "").strip()
    match = _VIDEO_CAPTION_HEADLINE.match(text)
    if match is None:
        return None
    title = match.group("title").strip()
    rest = match.group("rest").strip()
    lead = match.group("lead").strip()
    if not title or not rest:
        return None
    body = f"{lead} {rest}".strip() if lead else rest
    return title, body


def build_detail_update(
    item: FeedItem,
    article_id: str,
    data: Dict[str, Any],
    *,
    detail_fetched_at: datetime,
) -> Dict[str, Any]:
    """Build a detail update payload using article content response data."""
    publish_time: Optional[int] = None
    for option in (data.get("publish_time"), item.publish_time):
        if not option:
            continue
        try:
            publish_time = int(option)
            break
        except (TypeError, ValueError):
            continue
    publish_iso = data.get("publish_time_iso") or to_iso(publish_time) or item.publish_time_iso
    title = (data.get("title") or item.title or "").strip()
    content_markdown = html_to_markdown(data.get("content") or "")
    if content_markdown.strip() == VIDEO_PLACEHOLDER and title:
        # 头条小视频的详情 content 只有视频播放器壳，html_to_markdown 后只剩
        # 「视频加载中...」；真正可用的文字在 title 的完整文案里。不处理的话
        # 正文永远命中不了教育关键词闸门（只查 content_markdown），稿件只会
        # 留在 raw_articles，在检索里显示「仅抓取未入库」。
        split = split_video_caption(title)
        if split is not None:
            title, content_markdown = split
        else:
            # 没有显式【标题】的文案无法可靠拆标题，保留原标题，整段当正文。
            content_markdown = title
    return {
        'token': item.token,
        'profile_url': item.profile_url,
        'article_id': str(article_id),
        'title': title,
        'source': (data.get("source") or data.get("detail_source") or item.source or "").strip(),
        'publish_time': publish_time,
        'publish_time_iso': parse_iso_datetime(publish_iso),
        'url': (data.get("url") or item.article_url or "").strip(),
        'summary': item.summary,
        'comment_count': item.comment_count,
        'digg_count': item.digg_count,
        'content_markdown': content_markdown,
        'detail_fetched_at': detail_fetched_at,
    }


__all__ = [
    "FeedItem",
    "PROFILE_NAME_TIMEOUT_SECONDS",
    "VIDEO_PLACEHOLDER",
    "parse_author_input",
    "fetch_feed_items",
    "fetch_profile_display_name",
    "DEFAULT_LIMIT",
    "feed_item_to_row",
    "build_detail_update",
    "resolve_article_id_from_feed",
    "split_video_caption",
]
