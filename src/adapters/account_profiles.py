from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, Optional
from urllib.parse import urlsplit

import requests
from bs4 import BeautifulSoup

from src.adapters import (
    http_21jingji,
    http_beijinghao,
    http_btime,
    http_chinadaily,
    http_qianlong,
    http_tencent,
    http_toutiao,
    http_xinjinghao,
)
from src.adapters.http_common import decode_response, strip_site_suffix


MAX_ACCOUNT_NAME_LENGTH = 200
MAX_ACCOUNT_TIMEOUT_SECONDS = 8.0


class AccountNameUnavailable(Exception):
    """Raised when an account profile does not expose a usable display name."""


def _name(value: Any) -> Optional[str]:
    cleaned = str(value or "").strip()
    return cleaned[:MAX_ACCOUNT_NAME_LENGTH] or None


def _request(
    session: requests.Session,
    url: str,
    *,
    timeout: float,
    params: Optional[dict[str, Any]] = None,
    headers: Optional[dict[str, str]] = None,
    page_label: str = "主页",
) -> requests.Response:
    budget = min(MAX_ACCOUNT_TIMEOUT_SECONDS, max(0.0, float(timeout)))
    if budget <= 0:
        raise AccountNameUnavailable(f"请求{page_label}超时")
    deadline = time.monotonic() + budget
    last_error = f"请求{page_label}失败"
    for attempt in range(2):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AccountNameUnavailable(f"请求{page_label}超时")
        try:
            response = session.get(
                url,
                params=params,
                headers=headers,
                timeout=remaining,
            )
        except requests.Timeout:
            last_error = f"请求{page_label}超时"
        except requests.RequestException as exc:
            detail = _name(exc) or "网络错误"
            last_error = f"请求{page_label}失败：{detail}"
        else:
            if response.status_code < 400:
                return response
            last_error = f"{page_label}返回 {response.status_code}"
            if response.status_code < 500:
                break
        if attempt == 0:
            continue
    raise AccountNameUnavailable(last_error)


def _resolve_tencent(
    normalized_identifier: str,
    *,
    timeout: float,
) -> str:
    try:
        profile = http_tencent.fetch_author_profile(
            normalized_identifier,
            session=http_tencent._session(),
            timeout=int(min(8, timeout)),
            retries=1,
        )
    except (json.JSONDecodeError, requests.JSONDecodeError, ValueError) as exc:
        raise AccountNameUnavailable("官方账号接口返回了无效数据") from exc
    except RuntimeError as exc:
        raise AccountNameUnavailable("官方账号接口返回失败") from exc
    name = _name(profile.get("name") or profile.get("nick"))
    if name is None:
        raise AccountNameUnavailable("官方账号接口里没有找到账号名")
    return name


def _resolve_btime_column(session: Any, profile_url: str, *, timeout: float) -> str:
    response = _request(
        session,
        profile_url,
        timeout=timeout,
        page_label="栏目页",
    )
    soup = BeautifulSoup(decode_response(response), "html.parser")
    title = _name(soup.title.get_text(" ", strip=True) if soup.title else None)
    name = _name(http_btime._strip_title_suffix(title or ""))
    if name is None:
        raise AccountNameUnavailable("栏目页里没有找到栏目名")
    return name


def _resolve_btime(
    normalized_identifier: str,
    profile_url: str,
    *,
    timeout: float,
) -> str:
    session = http_btime._session()
    if http_btime.is_btv_identifier(normalized_identifier):
        return _resolve_btime_column(session, profile_url, timeout=timeout)
    response = _request(
        session,
        http_btime.LIST_API_URL,
        params=http_btime._build_list_params(normalized_identifier),
        headers={"Referer": profile_url},
        timeout=timeout,
        page_label="账号列表接口",
    )
    try:
        payload = response.json()
    except (json.JSONDecodeError, requests.JSONDecodeError, ValueError) as exc:
        raise AccountNameUnavailable("账号列表接口返回了无效数据") from exc
    if payload.get("code") not in (None, 0):
        raise AccountNameUnavailable("账号列表接口返回失败")
    container = payload.get("data") or {}
    rows = container.get("data") if isinstance(container, dict) else None
    for row in rows if isinstance(rows, list) else []:
        data = row.get("data") if isinstance(row, dict) else None
        if not isinstance(data, dict):
            continue
        row_uid = _name(data.get("create_uid") or data.get("author_uid"))
        if row_uid and row_uid != normalized_identifier:
            continue
        name = _name(data.get("create_name") or data.get("source"))
        if name:
            return name
    raise AccountNameUnavailable("账号列表里没有找到账号名")


def _resolve_beijinghao(profile_url: str, *, timeout: float) -> str:
    session = http_beijinghao._session()
    category_entry = http_beijinghao.parse_category_input(profile_url)
    if category_entry is not None:
        # 客户端栏目分类页的 <title> 由 JS 事后写入，服务端拿到的是空标题；
        # 页面自己渲染标题用的栏目分类清单才是名称来源。
        response = _request(
            session,
            http_beijinghao.category_meta_url(category_entry),
            headers={"Referer": profile_url},
            timeout=timeout,
            page_label="栏目分类接口",
        )
        try:
            payload = response.json()
        except (json.JSONDecodeError, requests.JSONDecodeError, ValueError) as exc:
            raise AccountNameUnavailable("栏目分类接口返回了无效数据") from exc
        name = _name(http_beijinghao.parse_category_meta_name(payload, category_entry))
        if name is None:
            raise AccountNameUnavailable("栏目分类接口里没有找到栏目名")
        return name
    channel_entry = http_beijinghao.parse_channel_input(profile_url)
    if channel_entry is not None:
        response = _request(
            session,
            channel_entry.home_url(),
            headers={"Referer": profile_url},
            timeout=timeout,
            page_label="频道接口",
        )
        try:
            payload = response.json()
        except (json.JSONDecodeError, requests.JSONDecodeError, ValueError) as exc:
            raise AccountNameUnavailable("频道接口返回了无效数据") from exc
        name = _name(http_beijinghao.parse_channel_name(payload))
        if name is None:
            raise AccountNameUnavailable("北京日报客户端里没有这个频道")
        return name
    response = _request(
        session,
        profile_url,
        headers={"Referer": profile_url},
        timeout=timeout,
    )
    soup = BeautifulSoup(decode_response(response), "html.parser")
    name = _name(soup.title.get_text(" ", strip=True) if soup.title else "")
    if name is None:
        raise AccountNameUnavailable("页面里没有找到账号名")
    return name


def _resolve_xinjinghao(
    normalized_identifier: str,
    profile_url: str,
    *,
    timeout: float,
) -> str:
    session = http_xinjinghao._session()
    if normalized_identifier.startswith(http_xinjinghao.COLUMN_IDENTIFIER_PREFIX):
        # 栏目没有号信息接口；栏目页是服务端渲染的，栏目名在头部 h3 与 <title>。
        response = _request(
            session,
            profile_url,
            headers={"Referer": profile_url},
            timeout=timeout,
            page_label="栏目页",
        )
        soup = BeautifulSoup(decode_response(response), "html.parser")
        heading = soup.select_one(".head .name h3")
        name = _name(heading.get_text(" ", strip=True)) if heading is not None else None
        if name is None and soup.title is not None:
            name = _name(soup.title.get_text(" ", strip=True))
        if name is None:
            raise AccountNameUnavailable("栏目页里没有找到栏目名")
        return name
    # 号信息接口失败还要回退主页，两次请求共享同一个预算，避免把
    # 「纯 HTTP 来源 8 秒」的上限翻倍。
    budget = min(MAX_ACCOUNT_TIMEOUT_SECONDS, max(0.0, float(timeout)))
    deadline = time.monotonic() + budget
    payload: Any = {}
    try:
        response = _request(
            session,
            http_xinjinghao.ACCOUNT_INFO_API_URL,
            params={"xjh_id": normalized_identifier},
            headers={"Referer": profile_url},
            timeout=budget,
            page_label="号信息接口",
        )
        payload = response.json()
    except (AccountNameUnavailable, requests.RequestException, ValueError):
        payload = {}
    if isinstance(payload, dict) and payload.get("code") in (None, 0, "0"):
        data = payload.get("data") or {}
        if isinstance(data, dict):
            name = _name(data.get("institution_name"))
            if name is not None:
                return name

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise AccountNameUnavailable("号信息接口解析超时")
    # 号信息接口不可用时回退主页：优先隐藏域，其次标题去掉「的主页」后缀。
    response = _request(
        session,
        profile_url,
        headers={"Referer": profile_url},
        timeout=remaining,
    )
    soup = BeautifulSoup(decode_response(response), "html.parser")
    hidden = soup.select_one("#xjh_name_hidden")
    name = _name(hidden.get("value")) if hidden is not None else None
    if name is None and soup.title is not None:
        title = soup.title.get_text(" ", strip=True)
        name = _name(re.sub(r"\s*的主页\s*$", "", title))
    if name is None:
        raise AccountNameUnavailable("页面里没有找到账号名")
    return name


def _resolve_21jingji(profile_url: str, *, timeout: float) -> str:
    session = http_21jingji._session()
    response = _request(
        session,
        profile_url,
        headers={"Referer": profile_url},
        timeout=timeout,
    )
    soup = BeautifulSoup(decode_response(response), "html.parser")
    # 频道导航当前项：div#navWrap 里带 cur 类的链接，文本就是栏目名（如「宏观」）
    active = soup.select_one("#navWrap a.cur")
    name = _name(active.get_text(" ", strip=True)) if active is not None else None
    if name is None:
        # 回退：按当前栏目路径找导航链接，不依赖站点是否给当前项加 cur 类
        path = urlsplit(profile_url).path.rstrip("/")
        for anchor in soup.select("#navWrap a[href]"):
            href_path = urlsplit(str(anchor.get("href") or "")).path.rstrip("/")
            if href_path == path:
                name = _name(anchor.get_text(" ", strip=True))
                if name is not None:
                    break
    if name is None and soup.title is not None:
        title = soup.title.get_text(" ", strip=True)
        name = _name(title.split("_")[0].split(" - ")[0])
    if name is None:
        raise AccountNameUnavailable("页面里没有找到栏目名")
    return name


def _resolve_chinadaily(profile_url: str, *, timeout: float) -> str:
    session = http_chinadaily._session()
    response = _request(
        session,
        profile_url,
        headers={"Referer": "https://cn.chinadaily.com.cn/"},
        timeout=timeout,
    )
    soup = BeautifulSoup(decode_response(response), "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    # 栏目页标题形如「地方资讯 - 中国日报网」，站点后缀不进账号名
    name = _name(strip_site_suffix(title, "中国日报网", "chinadaily"))
    if name is None:
        raise AccountNameUnavailable("页面里没有找到栏目名")
    return name


def _resolve_qianlong(profile_url: str, *, timeout: float) -> str:
    session = http_qianlong._create_session(timeout)
    try:
        response = _request(
            session,
            profile_url,
            headers={"Referer": "https://www.qianlong.com/"},
            timeout=timeout,
        )
    finally:
        session.close()
    soup = BeautifulSoup(decode_response(response), "html.parser")
    # 千龙栏目页标题本身就是完整名称（如「千龙网-北京」「千龙网-教育」），直接使用
    name = _name(soup.title.get_text(" ", strip=True) if soup.title else "")
    if name is None:
        raise AccountNameUnavailable("页面里没有找到栏目名")
    return name


def _resolve_toutiao(
    normalized_identifier: str,
    profile_url: str,
    *,
    timeout: float,
) -> str:
    # 头条反爬下纯 HTTP 拿不到名称，只能走与抓取流程同款的无头浏览器路径；
    # 每次解析都要启动浏览器，预算必须留给真正没有名称的账号（见 service 层）。
    try:
        name = http_toutiao.fetch_profile_display_name(
            normalized_identifier,
            profile_url,
            timeout_seconds=min(
                http_toutiao.PROFILE_NAME_TIMEOUT_SECONDS,
                max(0.0, float(timeout)),
            ),
        )
    except (asyncio.TimeoutError, TimeoutError):
        raise AccountNameUnavailable("头条主页请求超时") from None
    except Exception as exc:
        raise AccountNameUnavailable(f"头条主页解析失败：{_name(exc) or '未知错误'}") from exc
    name = _name(name)
    if name is None:
        raise AccountNameUnavailable("头条主页 feed 里没有可用的账号名")
    return name


def resolve_account_name(
    source: str,
    *,
    normalized_identifier: str,
    profile_url: str,
    timeout: float,
) -> str:
    """Resolve one account name without writing application data."""
    try:
        if source == "tencent":
            return _resolve_tencent(normalized_identifier, timeout=timeout)
        if source == "btime":
            return _resolve_btime(
                normalized_identifier,
                profile_url,
                timeout=timeout,
            )
        if source == "beijinghao":
            return _resolve_beijinghao(profile_url, timeout=timeout)
        if source == "xinjinghao":
            return _resolve_xinjinghao(
                normalized_identifier,
                profile_url,
                timeout=timeout,
            )
        if source == "21jingji":
            return _resolve_21jingji(profile_url, timeout=timeout)
        if source == "chinadaily":
            return _resolve_chinadaily(profile_url, timeout=timeout)
        if source == "qianlong":
            return _resolve_qianlong(profile_url, timeout=timeout)
        if source == "toutiao":
            return _resolve_toutiao(
                normalized_identifier,
                profile_url,
                timeout=timeout,
            )
        raise AccountNameUnavailable("不支持的账号来源")
    except AccountNameUnavailable:
        raise
    except Exception as exc:
        raise AccountNameUnavailable("解析账号名失败") from exc


__all__ = ["AccountNameUnavailable", "resolve_account_name"]
