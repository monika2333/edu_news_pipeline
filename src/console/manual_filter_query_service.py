"""
manual_filter_query_service.py

Query-facing manual filter service helpers.
"""
from __future__ import annotations

from datetime import date
import logging
from typing import Any, Dict, List, Optional

from src.adapters.db_postgres_core import get_adapter

from .search_terms import normalize_search_terms

from .manual_filter_cluster import cluster_pending, refresh_clusters
from .manual_filter_helpers import (
    DEFAULT_REPORT_TYPE,
    _normalize_report_type,
    normalize_candidate_refine_filters,
    normalize_discard_filters,
)
from .manual_filter_serializers import serialize_manual_filter_item
from .submission_archive_service import attach_duplicate_badges

logger = logging.getLogger(__name__)


def _paginate_by_status(
    manual_status: str,
    *,
    owner_user_id: str,
    limit: int,
    offset: int,
    only_ready: bool = False,
    region: Optional[str] = None,
    sentiment: Optional[str] = None,
    report_type: Optional[str] = DEFAULT_REPORT_TYPE,
    order_by_decided_at: bool = False,
    terms: Optional[List[str]] = None,
    duty_unprocessed_only: bool = False,
    refine_filters: Optional[Dict[str, Any]] = None,
    discard_filters: Optional[Dict[str, Any]] = None,
    created_on: Optional[date] = None,
) -> Dict[str, Any]:
    adapter = get_adapter()
    limit = max(1, min(int(limit or 30), 200))
    offset = max(0, int(offset or 0))
    target_report_type = (
        _normalize_report_type(report_type)
        if report_type is not None
        else None
    )
    fetch_kwargs = {
        "owner_user_id": owner_user_id,
        "status": manual_status,
        "limit": limit,
        "offset": offset,
        "only_ready": only_ready,
        "region": region,
        "sentiment": sentiment,
        "report_type": target_report_type,
        "order_by_decided_at": order_by_decided_at,
        "terms": terms,
        "duty_unprocessed_only": duty_unprocessed_only,
        **(refine_filters or {}),
        **(discard_filters or {}),
    }
    if created_on is not None:
        fetch_kwargs["created_on"] = created_on
    rows, total = adapter.manual_reviews.fetch(  # type: ignore[attr-defined]
        **fetch_kwargs,
    )
    items: List[Dict[str, Any]] = []
    for record in rows:
        items.append(
            serialize_manual_filter_item(
                dict(record),
                fallback_status=manual_status,
                report_type=target_report_type or DEFAULT_REPORT_TYPE,
            )
        )
    attach_duplicate_badges(items, adapter=adapter)
    return {"items": items, "total": total, "limit": limit, "offset": offset}


def _list_candidate_search(
    *,
    owner_user_id: str,
    limit: int,
    offset: int,
    region: Optional[str],
    sentiment: Optional[str],
    terms: Optional[List[str]],
    created_before: Optional[date],
    report_type: Optional[str],
    duty_unprocessed_only: bool,
    refine_filters: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    adapter = get_adapter()
    fetch_kwargs = {
        "owner_user_id": owner_user_id,
        "terms": terms,
        "created_before": created_before,
        "limit": limit,
        "offset": offset,
        "region": region,
        "sentiment": sentiment,
        "report_type": report_type,
        "duty_unprocessed_only": duty_unprocessed_only,
        **(refine_filters or {}),
    }
    rows, total = adapter.manual_reviews.search_candidates(  # type: ignore[attr-defined]
        **fetch_kwargs,
    )
    items = [
        serialize_manual_filter_item(
            dict(record),
            fallback_status="pending",
            report_type=report_type or DEFAULT_REPORT_TYPE,
        )
        for record in rows
    ]
    attach_duplicate_badges(items, adapter=adapter)
    return {
        "items": items,
        "total": total,
        "limit": limit,
        "offset": offset,
        "view_mode": "search",
    }


def _list_candidate_browse(
    *,
    owner_user_id: str,
    limit: int,
    offset: int,
    region: Optional[str],
    sentiment: Optional[str],
    cluster: bool,
    cluster_threshold: Optional[float],
    report_type: Optional[str],
    duty_unprocessed_only: bool,
    refine_filters: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if cluster:
        result = cluster_pending(
            owner_user_id=owner_user_id,
            region=region,
            sentiment=sentiment,
            limit=limit,
            offset=offset,
            cluster_threshold=cluster_threshold,
            report_type=report_type,
            duty_unprocessed_only=duty_unprocessed_only,
            **(refine_filters or {}),
        )
        cluster_items = [
            item
            for cluster_record in result.get("clusters") or []
            for item in cluster_record.get("items") or []
        ]
        attach_duplicate_badges(cluster_items, adapter=get_adapter())
        return result
    result = _paginate_by_status(
        "pending",
        owner_user_id=owner_user_id,
        limit=limit,
        offset=offset,
        only_ready=True,
        region=region,
        sentiment=sentiment,
        report_type=report_type,
        duty_unprocessed_only=duty_unprocessed_only,
        refine_filters=refine_filters,
    )
    result["view_mode"] = "browse"
    return result


def list_candidates(
    *,
    owner_user_id: str,
    limit: int = 30,
    offset: int = 0,
    region: Optional[str] = None,
    sentiment: Optional[str] = None,
    cluster: bool = False,
    cluster_threshold: Optional[float] = None,
    q: Optional[str] = None,
    created_before: Optional[date] = None,
    view_mode: Optional[str] = None,
    report_type: str = DEFAULT_REPORT_TYPE,
    duty_unprocessed_only: bool = False,
    hour_from: Any = None,
    hour_to: Any = None,
    duplicate_state: Any = None,
    min_score: Any = None,
    max_score: Any = None,
) -> Dict[str, Any]:
    region = region if region in ("internal", "external") else None
    sentiment = sentiment if sentiment in ("positive", "negative") else None
    del report_type
    target_report_type = None
    refine_filters = normalize_candidate_refine_filters(
        hour_from=hour_from,
        hour_to=hour_to,
        duplicate_state=duplicate_state,
        min_score=min_score,
        max_score=max_score,
    )
    terms = normalize_search_terms(q) or None
    search_mode = (
        (view_mode or "").strip().lower() == "search"
        or terms is not None
        or created_before is not None
    )
    logger.info(
        "Listing candidates: limit=%s offset=%s region=%s sentiment=%s report_scope=%s view_mode=%s",
        limit,
        offset,
        region,
        sentiment,
        "all",
        "search" if search_mode else "browse",
    )
    if search_mode:
        return _list_candidate_search(
            owner_user_id=owner_user_id,
            region=region,
            sentiment=sentiment,
            limit=limit,
            offset=offset,
            terms=terms,
            created_before=created_before,
            report_type=target_report_type,
            duty_unprocessed_only=duty_unprocessed_only,
            refine_filters=refine_filters,
        )
    return _list_candidate_browse(
        owner_user_id=owner_user_id,
        limit=limit,
        offset=offset,
        region=region,
        sentiment=sentiment,
        cluster=cluster,
        cluster_threshold=cluster_threshold,
        report_type=target_report_type,
        duty_unprocessed_only=duty_unprocessed_only,
        refine_filters=refine_filters,
    )


def list_review(
    decision: str,
    *,
    owner_user_id: str,
    limit: int = 30,
    offset: int = 0,
    report_type: str = DEFAULT_REPORT_TYPE,
    created_on: Optional[date] = None,
) -> Dict[str, Any]:
    decision = decision if decision in ("selected", "backup") else "selected"
    target_report_type = _normalize_report_type(report_type)
    logger.info(
        "Listing review items: decision=%s limit=%s offset=%s report_type=%s created_on=%s",
        decision,
        limit,
        offset,
        target_report_type,
        created_on,
    )
    return _paginate_by_status(
        decision,
        owner_user_id=owner_user_id,
        limit=limit,
        offset=offset,
        only_ready=False,
        report_type=target_report_type,
        created_on=created_on,
    )


def list_discarded(
    *,
    owner_user_id: str,
    limit: int = 30,
    offset: int = 0,
    report_type: str = DEFAULT_REPORT_TYPE,
    q: Optional[str] = None,
    region: Optional[str] = None,
    sentiment: Optional[str] = None,
    min_score: Any = None,
    max_score: Any = None,
    decided_since: Any = None,
    batch_decided_at: Any = None,
) -> Dict[str, Any]:
    del report_type
    # 放弃页条件与两端路由共用同一份归一化（列表与按条件恢复同口径）；
    # 关键词与多词检索同口径：service 层切词，adapter 收 terms 逐词 AND
    discard_filters = normalize_discard_filters(
        region=region,
        sentiment=sentiment,
        q=q,
        min_score=min_score,
        max_score=max_score,
        decided_since=decided_since,
        batch_decided_at=batch_decided_at,
    )
    terms = normalize_search_terms(discard_filters["q"] or "") or None
    logger.info(
        "Listing discarded items: limit=%s offset=%s report_scope=all region=%s "
        "sentiment=%s min_score=%s max_score=%s decided_since=%s batch=%s terms=%s",
        limit,
        offset,
        discard_filters["region"],
        discard_filters["sentiment"],
        discard_filters["min_score"],
        discard_filters["max_score"],
        discard_filters["decided_since"],
        discard_filters["batch_decided_at"] is not None,
        terms,
    )
    return _paginate_by_status(
        "discarded",
        owner_user_id=owner_user_id,
        limit=limit,
        offset=offset,
        only_ready=False,
        report_type=None,
        order_by_decided_at=True,
        terms=terms,
        discard_filters={
            key: value for key, value in discard_filters.items() if key != "q"
        },
    )


def list_discarded_batches(
    *,
    owner_user_id: str,
) -> Dict[str, Any]:
    """放弃页「最近批次」下拉：当前管理员按 decided_at 分组的已放弃计数。"""
    items = get_adapter().manual_reviews.fetch_discarded_batches(
        owner_user_id=owner_user_id,
    )
    return {"items": items}


def status_counts(
    report_type: str = DEFAULT_REPORT_TYPE,
    *,
    owner_user_id: str,
) -> Dict[str, int]:
    adapter = get_adapter()
    target_report_type = _normalize_report_type(report_type)
    return adapter.manual_reviews.status_counts(  # type: ignore[attr-defined]
        owner_user_id=owner_user_id,
        report_type=target_report_type,
    )


def trigger_clustering() -> Dict[str, Any]:
    refreshed = refresh_clusters()
    return {"refreshed": refreshed}


__all__ = [
    "list_candidates",
    "list_review",
    "list_discarded",
    "list_discarded_batches",
    "status_counts",
    "trigger_clustering",
]
