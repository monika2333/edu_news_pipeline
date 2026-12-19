"""Facade for the owner-scoped manual-review queue adapter.

Every supported name is re-exported explicitly rather than with ``import *``.
The implementation lives in sibling modules; ``AGENTS.md`` records which one
owns each active query or write path.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Sequence, Tuple

from src.adapters.db_postgres_manual_reviews._base import (
    CREATED_LOCAL_DATE_EXPRESSION,
    DUTY_UNPROCESSED_SQL,
    MANUAL_REVIEW_DECISION_LOCK_ID,
    MANUAL_REVIEW_SELECT_COLUMNS,
    REVIEW_CATEGORY_OVERRIDE_KEYS,
    ManualReviewConflictError,
    SCORE_FEEDBACK_JOIN,
    SEARCH_TEXT_EXPRESSION,
    category_override_value,
    fetch_news_summary_categories,
    manual_review_max_rank,
    report_type_expr,
    review_category_expressions,
)
from src.adapters.db_postgres_manual_reviews._clusters import (
    delete_manual_clusters,
    fetch_manual_clusters,
    insert_manual_clusters,
    release_advisory_lock,
    try_advisory_lock,
)
from src.adapters.db_postgres_manual_reviews._counts import manual_review_status_counts
from src.adapters.db_postgres_manual_reviews._filters import (
    _build_manual_candidate_filters,
    count_manual_candidates_before_date,
    count_review_bucket_before_date,
    fetch_discarded_manual_reviews_for_update,
    fetch_manual_candidates_before_date_for_update,
    fetch_review_bucket_before_date_for_update,
    restore_discarded_manual_reviews_by_filter,
    search_manual_candidates,
)
from src.adapters.db_postgres_manual_reviews._imports import (
    import_shift_reviews_into_manual,
    preview_shift_reviews_for_manual,
)
from src.adapters.db_postgres_manual_reviews._queries import (
    enqueue_manual_review,
    fetch_discarded_batches,
    fetch_manual_cluster_sources,
    fetch_manual_reviews,
    fetch_review_buckets_for_update,
)
from src.adapters.db_postgres_manual_reviews._versions import (
    allocate_manual_review_decision_ranks,
    fetch_manual_review_rows,
    update_manual_review_order_as_user,
    update_manual_review_statuses_with_versions,
    update_manual_review_summaries_with_versions,
)
from src.adapters.db_postgres_manual_reviews._writes import update_manual_review_statuses
from src.domain.report_type import normalize_report_type as normalize_report_type_value

if TYPE_CHECKING:
    from src.adapters.db_postgres_core import PostgresAdapter

class ManualReviewsNamespace:
    """Single-table access to manual review queues and cluster cache."""

    def __init__(self, adapter: PostgresAdapter) -> None:
        self._adapter = adapter

    def fetch(
        self,
        *,
        owner_user_id: str,
        status: str,
        limit: int,
        offset: int,
        only_ready: bool = False,
        region: Optional[str] = None,
        sentiment: Optional[str] = None,
        report_type: Optional[str] = None,
        order_by_decided_at: bool = False,
        terms: Optional[Sequence[str]] = None,
        duty_unprocessed_only: bool = False,
        hour_from: Optional[int] = None,
        hour_to: Optional[int] = None,
        duplicate_state: Optional[str] = None,
        min_score: Optional[float] = None,
        max_score: Optional[float] = None,
        decided_since: Optional[date] = None,
        batch_decided_at: Optional[datetime] = None,
        created_on: Optional[date] = None,
    ) -> Tuple[List[Dict[str, Any]], int]:
        with self._adapter._cursor() as cur:
            return fetch_manual_reviews(
                cur,
                owner_user_id=owner_user_id,
                status=status,
                limit=limit,
                offset=offset,
                only_ready=only_ready,
                region=region,
                sentiment=sentiment,
                report_type=report_type,
                order_by_decided_at=order_by_decided_at,
                terms=terms,
                duty_unprocessed_only=duty_unprocessed_only,
                hour_from=hour_from,
                hour_to=hour_to,
                duplicate_state=duplicate_state,
                min_score=min_score,
                max_score=max_score,
                decided_since=decided_since,
                batch_decided_at=batch_decided_at,
                created_on=created_on,
            )

    def fetch_cluster_sources(
        self,
        *,
        fetch_limit: int = 5000,
    ) -> List[Dict[str, Any]]:
        with self._adapter._cluster_transaction() as cur:
            return fetch_manual_cluster_sources(
                cur,
                fetch_limit=fetch_limit,
            )

    def search_candidates(
        self,
        *,
        owner_user_id: str,
        terms: Optional[Sequence[str]] = None,
        created_before: Optional[date] = None,
        limit: int = 30,
        offset: int = 0,
        region: Optional[str] = None,
        sentiment: Optional[str] = None,
        report_type: Optional[str] = None,
        duty_unprocessed_only: bool = False,
        hour_from: Optional[int] = None,
        hour_to: Optional[int] = None,
        duplicate_state: Optional[str] = None,
        min_score: Optional[float] = None,
        max_score: Optional[float] = None,
    ) -> Tuple[List[Dict[str, Any]], int]:
        with self._adapter._cursor() as cur:
            return search_manual_candidates(
                cur,
                owner_user_id=owner_user_id,
                terms=terms,
                created_before=created_before,
                limit=limit,
                offset=offset,
                region=region,
                sentiment=sentiment,
                report_type=report_type,
                duty_unprocessed_only=duty_unprocessed_only,
                hour_from=hour_from,
                hour_to=hour_to,
                duplicate_state=duplicate_state,
                min_score=min_score,
                max_score=max_score,
            )

    def count_candidates_before_date(
        self,
        *,
        owner_user_id: str,
        region: str,
        sentiment: str,
        terms: Optional[Sequence[str]] = None,
        created_before: Optional[date] = None,
        report_type: Optional[str] = None,
        duty_unprocessed_only: bool = False,
        hour_from: Optional[int] = None,
        hour_to: Optional[int] = None,
        duplicate_state: Optional[str] = None,
        min_score: Optional[float] = None,
        max_score: Optional[float] = None,
    ) -> int:
        with self._adapter._cursor() as cur:
            return count_manual_candidates_before_date(
                cur,
                owner_user_id=owner_user_id,
                region=region,
                sentiment=sentiment,
                terms=terms,
                created_before=created_before,
                report_type=report_type,
                duty_unprocessed_only=duty_unprocessed_only,
                hour_from=hour_from,
                hour_to=hour_to,
                duplicate_state=duplicate_state,
                min_score=min_score,
                max_score=max_score,
            )

    def fetch_discarded_batches(
        self,
        *,
        owner_user_id: str,
    ) -> List[Dict[str, Any]]:
        with self._adapter._cursor() as cur:
            return fetch_discarded_batches(
                cur,
                owner_user_id=owner_user_id,
            )

    def restore_discarded_by_filter(
        self,
        *,
        owner_user_id: str,
        actor_username: str,
        actor_user_id: str,
        region: Optional[str] = None,
        sentiment: Optional[str] = None,
        terms: Optional[Sequence[str]] = None,
        min_score: Optional[float] = None,
        max_score: Optional[float] = None,
        decided_since: Optional[date] = None,
        batch_decided_at: Optional[datetime] = None,
        dry_run: bool = True,
    ) -> Dict[str, Any]:
        with self._adapter.transaction() as cur:
            return restore_discarded_manual_reviews_by_filter(
                cur,
                owner_user_id=owner_user_id,
                actor_username=actor_username,
                actor_user_id=actor_user_id,
                region=region,
                sentiment=sentiment,
                terms=terms,
                min_score=min_score,
                max_score=max_score,
                decided_since=decided_since,
                batch_decided_at=batch_decided_at,
                dry_run=dry_run,
            )

    def count_review_bucket_before_date(
        self,
        *,
        owner_user_id: str,
        status: str,
        report_type: str,
        created_before: date,
    ) -> int:
        with self._adapter._cursor() as cur:
            return count_review_bucket_before_date(
                cur,
                owner_user_id=owner_user_id,
                status=status,
                report_type=report_type,
                created_before=created_before,
            )

    def fetch_review_bucket_before_date_for_update(
        self,
        *,
        owner_user_id: str,
        status: str,
        report_type: str,
        created_before: date,
    ) -> List[Dict[str, Any]]:
        with self._adapter._cursor() as cur:
            return fetch_review_bucket_before_date_for_update(
                cur,
                owner_user_id=owner_user_id,
                status=status,
                report_type=report_type,
                created_before=created_before,
            )

    def replace_clusters(self, clusters: Sequence[Mapping[str, Any]]) -> int:
        with self._adapter._cluster_transaction() as cur:
            delete_manual_clusters(cur)
            return insert_manual_clusters(cur, clusters)

    def fetch_clusters(
        self,
        *,
        owner_user_id: str,
        bucket_key: Optional[str] = None,
        duty_unprocessed_only: bool = False,
        hour_from: Optional[int] = None,
        hour_to: Optional[int] = None,
        duplicate_state: Optional[str] = None,
        min_score: Optional[float] = None,
        max_score: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        with self._adapter._cluster_transaction() as cur:
            return fetch_manual_clusters(
                cur,
                owner_user_id=owner_user_id,
                bucket_key=bucket_key,
                duty_unprocessed_only=duty_unprocessed_only,
                hour_from=hour_from,
                hour_to=hour_to,
                duplicate_state=duplicate_state,
                min_score=min_score,
                max_score=max_score,
            )

    def status_counts(
        self,
        *,
        owner_user_id: str,
        report_type: Optional[str] = None,
    ) -> Dict[str, int]:
        with self._adapter._cursor() as cur:
            return manual_review_status_counts(
                cur,
                owner_user_id=owner_user_id,
                report_type=report_type,
            )

    def max_rank(
        self,
        status: str,
        *,
        owner_user_id: str,
        report_type: Optional[str] = None,
    ) -> float:
        with self._adapter._cursor() as cur:
            return manual_review_max_rank(
                cur,
                status,
                owner_user_id=owner_user_id,
                report_type=report_type,
            )

    def preview_shift_reviews(
        self,
        *,
        owner_user_id: str,
        shift_id: str,
        article_ids: Sequence[str],
    ) -> List[Dict[str, Any]]:
        with self._adapter._cursor() as cur:
            return preview_shift_reviews_for_manual(
                cur,
                owner_user_id=owner_user_id,
                shift_id=shift_id,
                article_ids=article_ids,
            )

__all__ = [
    "MANUAL_REVIEW_DECISION_LOCK_ID",
    "ManualReviewsNamespace",
    "ManualReviewConflictError",
    "REVIEW_CATEGORY_OVERRIDE_KEYS",
    "allocate_manual_review_decision_ranks",
    "category_override_value",
    "count_review_bucket_before_date",
    "delete_manual_clusters",
    "enqueue_manual_review",
    "fetch_discarded_batches",
    "fetch_discarded_manual_reviews_for_update",
    "fetch_manual_clusters",
    "fetch_manual_candidates_before_date_for_update",
    "fetch_news_summary_categories",
    "fetch_review_buckets_for_update",
    "fetch_manual_cluster_sources",
    "fetch_manual_reviews",
    "fetch_manual_review_rows",
    "fetch_review_bucket_before_date_for_update",
    "import_shift_reviews_into_manual",
    "insert_manual_clusters",
    "manual_review_max_rank",
    "manual_review_status_counts",
    "normalize_report_type_value",
    "preview_shift_reviews_for_manual",
    "report_type_expr",
    "release_advisory_lock",
    "restore_discarded_manual_reviews_by_filter",
    "review_category_expressions",
    "try_advisory_lock",
    "update_manual_review_statuses",
    "update_manual_review_statuses_with_versions",
    "update_manual_review_order_as_user",
    "update_manual_review_summaries_with_versions",
]
