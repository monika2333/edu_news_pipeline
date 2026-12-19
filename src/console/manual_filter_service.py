"""
manual_filter_service.py

Read-only query entry point for manual filter operations.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, Optional

from .manual_filter_cluster import DEFAULT_CLUSTER_THRESHOLD
from .manual_filter_duplicate_service import check_duplicates as _check_duplicates
from .manual_filter_helpers import DEFAULT_REPORT_TYPE, VALID_REPORT_TYPES
from .manual_filter_query_service import (
    list_candidates as _list_candidates,
    list_discarded as _list_discarded,
    list_discarded_batches as _list_discarded_batches,
    list_review as _list_review,
    status_counts as _status_counts,
    trigger_clustering as _trigger_clustering,
)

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
    hour_from: Optional[int] = None,
    hour_to: Optional[int] = None,
    duplicate_state: Optional[str] = None,
    min_score: Optional[float] = None,
    max_score: Optional[float] = None,
) -> Dict[str, Any]:
    return _list_candidates(
        owner_user_id=owner_user_id,
        limit=limit,
        offset=offset,
        region=region,
        sentiment=sentiment,
        cluster=cluster,
        cluster_threshold=cluster_threshold,
        q=q,
        created_before=created_before,
        view_mode=view_mode,
        report_type=report_type,
        duty_unprocessed_only=duty_unprocessed_only,
        hour_from=hour_from,
        hour_to=hour_to,
        duplicate_state=duplicate_state,
        min_score=min_score,
        max_score=max_score,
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
    return _list_review(
        decision,
        owner_user_id=owner_user_id,
        limit=limit,
        offset=offset,
        report_type=report_type,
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
    min_score: Optional[float] = None,
    max_score: Optional[float] = None,
    decided_since: Optional[date] = None,
    batch_decided_at: Optional[datetime] = None,
) -> Dict[str, Any]:
    return _list_discarded(
        owner_user_id=owner_user_id,
        limit=limit,
        offset=offset,
        report_type=report_type,
        q=q,
        region=region,
        sentiment=sentiment,
        min_score=min_score,
        max_score=max_score,
        decided_since=decided_since,
        batch_decided_at=batch_decided_at,
    )


def list_discarded_batches(
    *,
    owner_user_id: str,
) -> Dict[str, Any]:
    return _list_discarded_batches(
        owner_user_id=owner_user_id,
    )


def status_counts(
    report_type: str = DEFAULT_REPORT_TYPE,
    *,
    owner_user_id: str,
) -> Dict[str, int]:
    return _status_counts(
        owner_user_id=owner_user_id,
        report_type=report_type,
    )


def trigger_clustering() -> Dict[str, Any]:
    return _trigger_clustering()


def check_duplicates(
    *,
    owner_user_id: str,
    report_type: str,
    decision: str,
) -> Dict[str, Any]:
    return _check_duplicates(
        owner_user_id=owner_user_id,
        report_type=report_type,
        decision=decision,
    )


__all__ = [
    "list_candidates",
    "list_review",
    "list_discarded",
    "list_discarded_batches",
    "status_counts",
    "trigger_clustering",
    "check_duplicates",
    "DEFAULT_REPORT_TYPE",
    "VALID_REPORT_TYPES",
    "DEFAULT_CLUSTER_THRESHOLD",
]
