from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

import psycopg
import pytest
from psycopg.rows import dict_row

from src.adapters import db_postgres_submission_archive
from src.config import get_settings
from src.domain.submission_archive_config import (
    COVERAGE_EXCLUDED_REPORT_TYPE,
    COVERAGE_EXCLUDED_SECTION,
    is_coverage_excluded,
)


class FakeCursor:
    def __init__(
        self,
        rows: Optional[list[dict[str, Any]]] = None,
        fetchone_rows: Optional[list[Optional[dict[str, Any]]]] = None,
        fetchall_rows: Optional[list[list[dict[str, Any]]]] = None,
    ) -> None:
        self.rows = rows or []
        self.fetchone_rows = fetchone_rows or []
        self.fetchall_rows = fetchall_rows or []
        self.fetchall_index = 0
        self.fetchone_index = 0
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def execute(
        self,
        query: str,
        params: tuple[Any, ...],
    ) -> None:
        self.calls.append((query, params))

    def fetchall(self) -> list[dict[str, Any]]:
        if self.fetchall_index < len(self.fetchall_rows):
            rows = self.fetchall_rows[self.fetchall_index]
            self.fetchall_index += 1
            return rows
        return self.rows

    def fetchone(self) -> Optional[dict[str, Any]]:
        if self.fetchone_index >= len(self.fetchone_rows):
            return None
        row = self.fetchone_rows[self.fetchone_index]
        self.fetchone_index += 1
        return row


class SqliteCursor:
    def __init__(
        self,
        *,
        reports: list[tuple[str, str, str, str, int]],
        items: list[tuple[str, str, Optional[str], str]],
    ) -> None:
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(
            """
            create table submitted_reports (
                id text primary key,
                report_type text not null,
                report_date text not null,
                imported_at text not null,
                item_count integer not null
            );
            create table submitted_report_items (
                id text primary key,
                report_id text not null,
                section text,
                link_status text not null
            );
            """
        )
        self.connection.executemany(
            "insert into submitted_reports values (?, ?, ?, ?, ?)",
            reports,
        )
        self.connection.executemany(
            "insert into submitted_report_items values (?, ?, ?, ?)",
            items,
        )
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.result: Optional[sqlite3.Cursor] = None

    def execute(self, query: str, params: tuple[Any, ...]) -> None:
        self.calls.append((query, params))
        self.result = self.connection.execute(query.replace("%s", "?"), params)

    def fetchall(self) -> list[dict[str, Any]]:
        assert self.result is not None
        return [dict(row) for row in self.result.fetchall()]

    def fetchone(self) -> Optional[dict[str, Any]]:
        assert self.result is not None
        row = self.result.fetchone()
        return dict(row) if row else None


def test_fetch_items_missing_embeddings_limits_candidates_to_active_window() -> None:
    cursor = FakeCursor()

    rows = db_postgres_submission_archive.fetch_items_missing_embeddings(
        cursor,
        lookback_days=15,
        limit=128,
    )

    assert rows == []
    query, params = cursor.calls[0]
    normalized = " ".join(query.split())
    assert "join submitted_reports r on r.id = i.report_id" in normalized
    assert "r.report_date >= current_date - (%s * interval '1 day')" in normalized
    assert "i.embedding is null" in normalized
    assert params == (15, 128)


def test_insert_report_persists_external_message_identity() -> None:
    cursor = FakeCursor(
        fetchone_rows=[
            {
                "id": "report-1",
                "ingest_source": "feishu",
                "source_message_id": "om_1",
            }
        ]
    )

    row = db_postgres_submission_archive.insert_report(
        cursor,
        report_type="wanbao",
        report_date=date(2026, 8, 21),
        compiled_date=date(2026, 8, 20),
        issue_no="总第1期",
        title_line="首都教育舆情",
        pasted_text="全文",
        ingest_source="feishu",
        source_message_id="om_1",
        source_sender_id="ou_owner",
        ignore_source_conflict=True,
    )

    assert row is not None
    query, params = cursor.calls[0]
    normalized = " ".join(query.split())
    assert "ingest_source" in normalized
    assert "source_message_id" in normalized
    assert "source_sender_id" in normalized
    assert "on conflict (ingest_source, source_message_id) do nothing" in normalized
    assert params[-3:] == ("feishu", "om_1", "ou_owner")


def test_fetch_report_by_source_message_returns_report_with_items() -> None:
    cursor = FakeCursor(
        rows=[{"id": "item-1", "title": "条目"}],
        fetchone_rows=[
            {"id": "report-1"},
            {"id": "report-1", "report_type": "wanbao"},
        ],
    )

    report = db_postgres_submission_archive.fetch_report_by_source_message(
        cursor,
        ingest_source="feishu",
        source_message_id="om_1",
    )

    assert report is not None
    assert report["id"] == "report-1"
    assert report["items"] == [
        {
            "id": "item-1",
            "title": "条目",
            "prior_match": None,
            "coverage_excluded": False,
        }
    ]
    assert cursor.calls[0][1] == ("feishu", "om_1")


def test_fetch_feedback_report_attaches_prior_match_summary() -> None:
    cursor = FakeCursor(
        fetchone_rows=[
            {"id": "report-1", "report_type": "feedback"},
        ],
        fetchall_rows=[
            [
                {
                    "id": "11111111-1111-1111-1111-111111111111",
                    "title": "反馈条目",
                }
            ],
            [
                {
                    "item_id": "11111111-1111-1111-1111-111111111111",
                    "status": "submitted",
                    "decidable": False,
                    "decision": None,
                    "top_similarity": 1,
                    "match_count": 2,
                }
            ],
        ],
    )

    report = db_postgres_submission_archive.fetch_report(cursor, "report-1")

    assert report is not None
    assert report["items"][0]["prior_match"] == {
        "status": "submitted",
        "decidable": False,
        "decision": None,
        "top_similarity": 1.0,
        "count": 2,
    }
    assert "submission_item_duplicate_matches" in cursor.calls[2][0]


@pytest.mark.parametrize(
    ("report_type", "section", "expected"),
    [
        ("zongbao", "重点关注舆情", True),
        ("zongbao", "新闻信息纵览", False),
        ("wanbao", "重点关注舆情", False),
        ("feedback", "重点关注舆情", False),
        ("feedback", "任意章节", False),
        ("zongbao", None, False),
    ],
)
def test_is_coverage_excluded_has_narrow_scope(
    report_type: str,
    section: Optional[str],
    expected: bool,
) -> None:
    assert is_coverage_excluded(report_type, section) is expected


@pytest.mark.parametrize(
    ("report_type", "expected_flags"),
    [
        ("zongbao", [True, False]),
        ("wanbao", [False, False]),
    ],
)
def test_fetch_report_attaches_coverage_excluded_flags(
    report_type: str,
    expected_flags: list[bool],
) -> None:
    cursor = FakeCursor(
        fetchone_rows=[{"id": "report-1", "report_type": report_type}],
        fetchall_rows=[
            [
                {
                    "id": "item-1",
                    "section": "重点关注舆情",
                },
                {
                    "id": "item-2",
                    "section": "新闻信息纵览",
                },
            ]
        ],
    )

    report = db_postgres_submission_archive.fetch_report(cursor, "report-1")

    assert report is not None
    assert [item["coverage_excluded"] for item in report["items"]] == (
        expected_flags
    )


def test_fetch_reports_applies_asymmetric_counts_only_to_zongbao() -> None:
    cursor = SqliteCursor(
        reports=[
            ("report-z", "zongbao", "2026-09-05", "2026-09-05", 7),
            ("report-w", "wanbao", "2026-09-04", "2026-09-04", 5),
            ("report-f", "feedback", "2026-09-03", "2026-09-03", 4),
        ],
        items=[
            ("z-1", "report-z", "重点关注舆情", "unmatched"),
            ("z-2", "report-z", "重点关注舆情", "rejected"),
            ("z-3", "report-z", "重点关注舆情", "matched"),
            ("z-4", "report-z", "重点关注舆情", "processing"),
            ("z-5", "report-z", "重点关注舆情", "pending"),
            ("z-6", "report-z", "新闻信息纵览", "unmatched"),
            ("z-7", "report-z", None, "rejected"),
            ("w-1", "report-w", "重点关注舆情", "unmatched"),
            ("w-2", "report-w", "重点关注舆情", "rejected"),
            ("w-3", "report-w", "重点关注舆情", "matched"),
            ("w-4", "report-w", "重点关注舆情", "processing"),
            ("w-5", "report-w", "重点关注舆情", "pending"),
            ("f-1", "report-f", "重点关注舆情", "unmatched"),
            ("f-2", "report-f", "重点关注舆情", "matched"),
            ("f-3", "report-f", "重点关注舆情", "processing"),
            ("f-4", "report-f", "重点关注舆情", "pending"),
        ],
    )

    rows, total = db_postgres_submission_archive.fetch_reports(
        cursor,
        report_type=None,
        date_from=None,
        date_to=None,
        limit=20,
        offset=0,
    )

    assert total == 3
    counts = {
        row["id"]: (
            row["item_count"],
            row["matched_count"],
            row["processing_count"],
            row["pending_count"],
            row["unmatched_count"],
        )
        for row in rows
    }
    assert counts == {
        "report-z": (7, 1, 1, 1, 2),
        "report-w": (5, 1, 1, 1, 2),
        "report-f": (4, 1, 1, 1, 1),
    }
    query, _params = cursor.calls[1]
    normalized = " ".join(query.split())
    assert (
        "count(i.id) filter (where i.link_status = 'matched') as matched_count"
        in normalized
    )
    assert "i.link_status = 'processing'" in normalized
    assert "i.link_status = 'pending'" in normalized
    assert (
        "where i.link_status in ('unmatched', 'rejected') and not "
        "( r.report_type is not distinct from %s "
        "and i.section is not distinct from %s )"
    ) in normalized
    exclusion_position = normalized.index(
        "r.report_type is not distinct from %s"
    )
    assert exclusion_position > normalized.index("as pending_count")


def test_fetch_reports_places_coverage_params_before_where_params() -> None:
    cursor = FakeCursor(
        fetchone_rows=[{"total": 0}],
        fetchall_rows=[[]],
    )
    date_from = date(2026, 9, 1)

    db_postgres_submission_archive.fetch_reports(
        cursor,
        report_type="zongbao",
        date_from=date_from,
        date_to=None,
        limit=25,
        offset=5,
    )

    _query, params = cursor.calls[1]
    assert params == (
        COVERAGE_EXCLUDED_REPORT_TYPE,
        COVERAGE_EXCLUDED_SECTION,
        "zongbao",
        date_from,
        25,
        5,
    )


def test_fetch_reports_unmatched_count_keeps_null_sections() -> None:
    cursor = SqliteCursor(
        reports=[
            ("report-z", "zongbao", "2026-09-05", "2026-09-05", 2),
        ],
        items=[
            ("z-1", "report-z", None, "unmatched"),
            ("z-2", "report-z", "重点关注舆情", "unmatched"),
        ],
    )

    rows, total = db_postgres_submission_archive.fetch_reports(
        cursor,
        report_type=None,
        date_from=None,
        date_to=None,
        limit=20,
        offset=0,
    )

    assert total == 1
    assert rows[0]["unmatched_count"] == 1
    query, _params = cursor.calls[1]
    normalized = " ".join(query.split())
    unmatched_filter = normalized.split(
        "as pending_count,", maxsplit=1
    )[1].split("as unmatched_count", maxsplit=1)[0]
    assert "i.section is not distinct from %s" in unmatched_filter
    assert "i.section = %s" not in unmatched_filter


def test_fetch_report_uses_prior_match_report_types_for_summary(
    monkeypatch: Any,
) -> None:
    cursor = FakeCursor(
        fetchone_rows=[{"id": "report-1", "report_type": "zongbao"}],
        fetchall_rows=[
            [{"id": "11111111-1111-1111-1111-111111111111"}],
            [
                {
                    "item_id": "11111111-1111-1111-1111-111111111111",
                    "status": "submitted",
                    "decidable": False,
                    "decision": None,
                    "top_similarity": 1,
                    "match_count": 1,
                }
            ],
        ],
    )
    monkeypatch.setattr(
        db_postgres_submission_archive,
        "PRIOR_MATCH_REPORT_TYPES",
        frozenset({"feedback", "zongbao"}),
    )

    report = db_postgres_submission_archive.fetch_report(cursor, "report-1")

    assert report is not None
    assert report["items"][0]["prior_match"] == {
        "status": "submitted",
        "decidable": False,
        "decision": None,
        "top_similarity": 1.0,
        "count": 1,
    }
    assert "submission_item_duplicate_matches" in cursor.calls[2][0]


def test_mark_prior_match_completed_sets_timestamp() -> None:
    cursor = FakeCursor()

    db_postgres_submission_archive.mark_prior_match_completed(
        cursor,
        "report-1",
    )

    query, params = cursor.calls[0]
    normalized = " ".join(query.split())
    assert "set prior_match_completed_at = now()" in normalized
    assert params == ("report-1",)


def test_search_items_builds_per_term_or_groups_joined_by_and() -> None:
    cursor = FakeCursor(
        rows=[{"id": "item-1", "source": "北京时间"}],
    )

    rows = db_postgres_submission_archive.search_items(
        cursor,
        terms=["北京时间", "双减"],
        limit=20,
    )

    assert rows == [{"id": "item-1", "source": "北京时间"}]
    query, params = cursor.calls[0]
    normalized = " ".join(query.split())
    expected_group = "(i.title ilike %s or i.body ilike %s or i.source ilike %s)"
    assert normalized.count(expected_group) == 2
    assert " and ".join([expected_group, expected_group]) in normalized
    assert params == (
        "%北京时间%", "%北京时间%", "%北京时间%",
        "%双减%", "%双减%", "%双减%",
        20,
    )


def test_search_items_escapes_like_wildcards_in_patterns() -> None:
    cursor = FakeCursor()

    db_postgres_submission_archive.search_items(
        cursor,
        terms=["a_c", "100%"],
        limit=20,
    )

    _, params = cursor.calls[0]
    assert params[:6] == (
        "%a\\_c%", "%a\\_c%", "%a\\_c%",
        "%100\\%%", "%100\\%%", "%100\\%%",
    )


def test_search_items_returns_empty_without_querying_for_no_terms() -> None:
    cursor = FakeCursor()

    rows = db_postgres_submission_archive.search_items(cursor, terms=[], limit=20)

    assert rows == []
    assert cursor.calls == []


def test_fetch_pending_links_filters_count_and_items_by_report() -> None:
    pending_item = {
        "id": "item-1",
        "report_id": "report-1",
        "candidate_title": "系统候选标题",
        "candidate_body": "系统候选正文",
        "candidate_source": "北京日报",
        "candidate_url": "https://example.com/article-1",
        "report_type": "zongbao",
        "report_date": date(2026, 9, 5),
    }
    cursor = FakeCursor(
        fetchone_rows=[{"total": 2}],
        fetchall_rows=[[pending_item]],
    )

    rows, total = db_postgres_submission_archive.fetch_pending_links(
        cursor,
        limit=1,
        offset=1,
        report_id="report-1",
    )

    assert rows == [pending_item]
    assert total == 2
    count_query, count_params = cursor.calls[0]
    detail_query, detail_params = cursor.calls[1]
    assert "where link_status = 'pending' and report_id = %s" in " ".join(
        count_query.split()
    )
    normalized_detail = " ".join(detail_query.split())
    assert "where i.link_status = 'pending' and i.report_id = %s" in (
        normalized_detail
    )
    assert count_params == ("report-1",)
    assert detail_params == ("report-1", 1, 1)
    for field in (
        "candidate_title",
        "candidate_body",
        "candidate_source",
        "candidate_url",
        "report_type",
        "report_date",
    ):
        assert field in normalized_detail
        assert field in rows[0]


@pytest.mark.parametrize("report_id", [None, ""])
def test_fetch_pending_links_without_report_filter_preserves_global_results(
    report_id: Optional[str],
) -> None:
    pending_items = [
        {"id": "item-newer", "report_id": "report-2"},
        {"id": "item-older", "report_id": "report-1"},
    ]
    cursor = FakeCursor(
        fetchone_rows=[{"total": 2}],
        fetchall_rows=[pending_items],
    )

    rows, total = db_postgres_submission_archive.fetch_pending_links(
        cursor,
        limit=50,
        offset=0,
        report_id=report_id,
    )

    assert rows == pending_items
    assert total == 2
    count_query, count_params = cursor.calls[0]
    detail_query, detail_params = cursor.calls[1]
    assert "report_id = %s" not in count_query
    assert "i.report_id = %s" not in detail_query
    assert "order by r.report_date desc, i.order_index" in " ".join(
        detail_query.split()
    )
    assert count_params == ()
    assert detail_params == (50, 0)


def test_fetch_pending_links_returns_empty_for_report_without_pending_items() -> None:
    cursor = FakeCursor(
        fetchone_rows=[{"total": 0}],
        fetchall_rows=[[]],
    )

    rows, total = db_postgres_submission_archive.fetch_pending_links(
        cursor,
        limit=50,
        offset=0,
        report_id="report-without-pending-items",
    )

    assert rows == []
    assert total == 0


def test_fetch_link_candidate_titles_only_reads_news_summaries() -> None:
    cursor = FakeCursor(
        [{"article_id": "article-1", "title": "测试标题"}]
    )

    rows = db_postgres_submission_archive.fetch_link_candidate_titles(
        cursor,
        compiled_date=date(2026, 7, 29),
        window_days=3,
    )

    assert rows == [{"article_id": "article-1", "title": "测试标题"}]
    assert len(cursor.calls) == 1
    query, params = cursor.calls[0]
    assert "from news_summaries ns" in query
    assert "manual_export_items" not in query
    assert params == (date(2026, 7, 29), 3, date(2026, 7, 29))


def test_fetch_link_candidate_bodies_uses_one_batch_query() -> None:
    cursor = FakeCursor(
        [
            {"article_id": "article-1", "body": "人工摘要"},
            {"article_id": "article-2", "body": "自动摘要"},
        ]
    )

    rows = db_postgres_submission_archive.fetch_link_candidate_bodies(
        cursor,
        article_ids=["article-1", "article-2"],
    )

    assert len(rows) == 2
    assert len(cursor.calls) == 1
    query, params = cursor.calls[0]
    assert "manual_export_items" not in query
    assert "latest_brief" not in query
    assert query.index("mr.summary") < query.index("ns.llm_summary")
    assert params == (["article-1", "article-2"],)


def test_fetch_link_candidate_bodies_skips_empty_batch() -> None:
    cursor = FakeCursor()

    rows = db_postgres_submission_archive.fetch_link_candidate_bodies(
        cursor,
        article_ids=[],
    )

    assert rows == []
    assert cursor.calls == []


_LINK_BODY_OWNER_ID = "33333333-3333-3333-3333-333333333333"


def _create_temp_link_body_tables(cur: psycopg.Cursor) -> None:
    for table in ("news_summaries", "manual_reviews"):
        cur.execute(
            f"CREATE TEMP TABLE {table} "
            f"(LIKE public.{table} INCLUDING DEFAULTS) ON COMMIT DROP"
        )


def _seed_link_body_summary(cur: psycopg.Cursor, article_id: str, llm_summary: str) -> None:
    cur.execute(
        "INSERT INTO news_summaries (article_id, llm_summary) VALUES (%s, %s)",
        (article_id, llm_summary),
    )


def _seed_link_body_manual_review(
    cur: psycopg.Cursor,
    article_id: str,
    *,
    status: str,
    summary: str,
    decided_at: Optional[datetime],
    updated_at: datetime,
) -> None:
    cur.execute(
        """
        INSERT INTO manual_reviews (
            owner_user_id, article_id, status, summary, decided_at, updated_at
        )
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (_LINK_BODY_OWNER_ID, article_id, status, summary, decided_at, updated_at),
    )


def test_fetch_link_candidate_bodies_prefers_manual_summary_with_real_sql() -> None:
    """回链正文取值优先级：manual_reviews.summary > news_summaries.llm_summary > ''。

    D 行的两条人工记录特意让 exported 行 decided_at 为空、updated_at 更旧：
    删掉 (candidate.status = 'exported') desc 排序项时，较新的 selected 行
    会经 updated_at 反超，用例随之失败。
    """
    settings = get_settings()
    now = datetime.now(timezone.utc)
    with psycopg.connect(
        host=settings.db_host,
        port=settings.db_port,
        user=settings.db_user,
        password=settings.db_password,
        dbname=settings.db_name,
        autocommit=False,
        row_factory=dict_row,
    ) as conn:
        with conn.cursor() as cur:
            _create_temp_link_body_tables(cur)
            _seed_link_body_summary(cur, "link-body-a", "自动摘要A")
            _seed_link_body_manual_review(
                cur,
                "link-body-a",
                status="selected",
                summary="人工摘要A",
                decided_at=now - timedelta(minutes=2),
                updated_at=now - timedelta(minutes=2),
            )
            _seed_link_body_summary(cur, "link-body-b", "自动摘要B")
            _seed_link_body_summary(cur, "link-body-c", "   ")
            _seed_link_body_manual_review(
                cur,
                "link-body-c",
                status="selected",
                summary="",
                decided_at=now - timedelta(minutes=1),
                updated_at=now - timedelta(minutes=1),
            )
            _seed_link_body_summary(cur, "link-body-d", "自动摘要D")
            _seed_link_body_manual_review(
                cur,
                "link-body-d",
                status="exported",
                summary="人工摘要D-archived",
                decided_at=None,
                updated_at=now - timedelta(minutes=30),
            )
            _seed_link_body_manual_review(
                cur,
                "link-body-d",
                status="selected",
                summary="人工摘要D-newer",
                decided_at=now - timedelta(minutes=5),
                updated_at=now - timedelta(minutes=5),
            )

            rows = db_postgres_submission_archive.fetch_link_candidate_bodies(
                cur,
                article_ids=["link-body-c", "link-body-a", "link-body-d", "link-body-b"],
            )

    assert [(row["article_id"], row["body"]) for row in rows] == [
        ("link-body-c", ""),
        ("link-body-a", "人工摘要A"),
        ("link-body-d", "人工摘要D-archived"),
        ("link-body-b", "自动摘要B"),
    ]


def test_fetch_manual_link_candidates_uses_inclusive_date_boundaries() -> None:
    cursor = FakeCursor(
        rows=[
            {"article_id": "article-3", "linked_items": []},
            {"article_id": "article-2", "linked_items": []},
            {"article_id": "article-1", "linked_items": []},
        ],
        fetchone_rows=[
            {
                "id": "item-1",
                "title": "存档标题",
                "body": "存档正文",
                "report_type": "zongbao",
                "report_date": date(2026, 8, 10),
                "compiled_date": date(2026, 8, 9),
                "link_status": "unmatched",
                "article_id": None,
            }
        ],
    )

    result = db_postgres_submission_archive.fetch_manual_link_candidates(
        cursor,
        item_id="item-1",
        terms=["招生"],
        window_days=15,
        limit=2,
        offset=4,
    )

    assert result is not None
    assert result["window_start"] == date(2026, 7, 25)
    assert result["window_end"] == date(2026, 8, 24)
    assert result["items"] == cursor.rows[:2]
    assert result["has_more"] is True
    assert len(cursor.calls) == 2
    query, params = cursor.calls[1]
    normalized = " ".join(query.split())
    assert "ns.created_at >= %s::date" in normalized
    assert "ns.created_at < %s::date + interval '1 day'" in normalized
    assert "coalesce(ns.title, '') ilike %s" in normalized
    assert "coalesce(ns.llm_summary, '') ilike %s" in normalized
    assert "content_markdown" not in query
    assert "count(" not in query.lower()
    assert "linked.link_status = 'matched'" in normalized
    assert "ns.created_at as ingested_at" in normalized
    assert params == (
        date(2026, 7, 25),
        date(2026, 8, 24),
        "%招生%",
        "%招生%",
        3,
        4,
    )


def test_fetch_manual_link_candidates_ands_every_term_across_fields() -> None:
    cursor = FakeCursor(
        rows=[],
        fetchone_rows=[
            {
                "id": "item-1",
                "title": "存档标题",
                "body": "存档正文",
                "report_type": "zongbao",
                "report_date": date(2026, 8, 10),
                "compiled_date": date(2026, 8, 9),
                "link_status": "unmatched",
                "article_id": None,
            }
        ],
    )

    result = db_postgres_submission_archive.fetch_manual_link_candidates(
        cursor,
        item_id="item-1",
        terms=["教育", "a%b_c"],
        window_days=15,
        limit=20,
        offset=0,
    )

    assert result is not None
    assert result["items"] == []
    query, params = cursor.calls[1]
    normalized = " ".join(query.split())
    # 每个词一组「标题或摘要任一命中」，组间 AND
    assert normalized.count(
        "(coalesce(ns.title, '') ilike %s or coalesce(ns.llm_summary, '') ilike %s)"
    ) == 2
    assert " and (coalesce(ns.title" in normalized
    # 通配符按字面匹配：% 与 _ 都被转义
    assert params == (
        date(2026, 7, 25),
        date(2026, 8, 24),
        "%教育%",
        "%教育%",
        "%a\\%b\\_c%",
        "%a\\%b\\_c%",
        21,
        0,
    )


def test_fetch_manual_link_candidates_without_terms_returns_empty_page() -> None:
    cursor = FakeCursor(
        fetchone_rows=[
            {
                "id": "item-1",
                "title": "存档标题",
                "body": "存档正文",
                "report_type": "zongbao",
                "report_date": date(2026, 8, 10),
                "compiled_date": date(2026, 8, 9),
                "link_status": "unmatched",
                "article_id": None,
            }
        ],
    )

    result = db_postgres_submission_archive.fetch_manual_link_candidates(
        cursor,
        item_id="item-1",
        terms=[],
        window_days=15,
        limit=20,
        offset=0,
    )

    assert result is not None
    assert result["items"] == []
    assert result["has_more"] is False
    # 只有取条目那一次查询，不做无条件候选检索
    assert len(cursor.calls) == 1


def test_manual_link_sets_matched_without_overwriting_automatic_evidence() -> None:
    updated = {
        "id": "item-1",
        "report_id": "report-1",
        "article_id": "article-manual",
        "link_status": "matched",
        "link_title_score": 0.71,
        "link_body_score": 0.62,
        "link_combined_score": 0.68,
        "best_candidate_article_id": "article-auto",
        "link_matched_at": "now",
        "link_decided_by": "user-1",
    }
    cursor = FakeCursor(
        fetchone_rows=[
            {"link_status": "unmatched", "article_exists": True},
            updated,
        ]
    )

    result = db_postgres_submission_archive.manual_link_item(
        cursor,
        item_id="item-1",
        article_id="article-manual",
        actor_user_id="user-1",
    )

    assert result == {"state": "updated", "item": updated}
    update_query, update_params = cursor.calls[1]
    set_clause = update_query.split("returning", maxsplit=1)[0]
    assert "link_status = 'matched'" in set_clause
    assert "link_status <> 'processing'" in set_clause
    assert "best_candidate_article_id" not in set_clause
    assert "link_title_score" not in set_clause
    assert "link_body_score" not in set_clause
    assert "link_combined_score" not in set_clause
    assert update_params == ("article-manual", "user-1", "item-1")


def test_manual_link_rejects_processing_item_before_update() -> None:
    cursor = FakeCursor(
        fetchone_rows=[
            {"link_status": "processing", "article_exists": True},
        ]
    )

    result = db_postgres_submission_archive.manual_link_item(
        cursor,
        item_id="item-1",
        article_id="article-1",
        actor_user_id="user-1",
    )

    assert result == {"state": "processing", "item": None}
    assert len(cursor.calls) == 1


def test_manual_unlink_returns_item_to_unmatched() -> None:
    updated = {
        "id": "item-1",
        "article_id": None,
        "link_status": "unmatched",
        "best_candidate_article_id": "article-auto",
        "link_title_score": 0.71,
        "link_body_score": 0.62,
        "link_combined_score": 0.68,
    }
    cursor = FakeCursor(
        fetchone_rows=[{"link_status": "matched"}, updated]
    )

    result = db_postgres_submission_archive.manual_unlink_item(
        cursor,
        item_id="item-1",
        actor_user_id="user-1",
    )

    assert result == {"state": "updated", "item": updated}
    update_query, update_params = cursor.calls[1]
    set_clause = update_query.split("returning", maxsplit=1)[0]
    assert "article_id = null" in set_clause
    assert "link_status = 'unmatched'" in set_clause
    assert "link_matched_at = null" in set_clause
    assert "link_status <> 'processing'" in set_clause
    assert "best_candidate_article_id" not in set_clause
    assert "link_title_score" not in set_clause
    assert update_params == ("user-1", "item-1")


def test_fetch_duplicate_match_details_returns_item_bodies() -> None:
    cursor = FakeCursor(
        [
            {
                "item_id": "11111111-1111-1111-1111-111111111111",
                "state": "suspected",
                "similarity": 0.96,
                "title": "条目一",
                "body": "报送稿正文一",
                "source": "北京日报",
                "report_date": date(2026, 8, 8),
                "report_type": "zongbao",
            }
        ]
    )

    rows = db_postgres_submission_archive.fetch_duplicate_match_details(
        cursor,
        "article-1",
    )

    assert rows == [
        {
            "item_id": "11111111-1111-1111-1111-111111111111",
            "state": "suspected",
            "similarity": 0.96,
            "title": "条目一",
            "body": "报送稿正文一",
            "source": "北京日报",
            "report_date": date(2026, 8, 8),
            "report_type": "zongbao",
        }
    ]
    assert len(cursor.calls) == 1
    query, params = cursor.calls[0]
    normalized = " ".join(query.split())
    assert "join submitted_report_items i on i.id = m.item_id" in normalized
    assert "join submitted_reports r on r.id = i.report_id" in normalized
    assert "m.state <> 'dismissed'" in normalized
    assert "order by r.report_date desc" in normalized
    assert "i.body" in query
    assert params == ("article-1",)


def test_fetch_news_for_submission_dedup_keeps_scope_and_reads_cache() -> None:
    cursor = FakeCursor()

    db_postgres_submission_archive.fetch_news_for_submission_dedup(
        cursor,
        limit=None,
    )

    query, params = cursor.calls[0]
    normalized = " ".join(query.split())
    assert "status = 'ready_for_export'" in normalized
    assert "created_at >=" in normalized
    assert "Asia/Shanghai" in normalized
    assert "dedup_embedding" in normalized
    assert "dedup_embedding_model" in normalized
    assert "dedup_source_hash" in normalized
    assert "dedup_embedded_at" in normalized
    assert params == ()


def test_prior_candidates_use_compiled_date_closed_window_and_news_types() -> None:
    cursor = FakeCursor()
    feedback_report_date = date(2026, 9, 2)
    feedback_compiled_date = feedback_report_date - timedelta(days=1)
    lookback_days = 7

    db_postgres_submission_archive.fetch_prior_submission_candidates(
        cursor,
        compiled_date=feedback_compiled_date,
        lookback_days=lookback_days,
    )

    query, params = cursor.calls[0]
    normalized = " ".join(query.split())
    assert "r.report_type = any(%s::text[])" in normalized
    assert "r.compiled_date >= %s" in normalized
    assert "r.compiled_date <= %s" in normalized
    where_clause = normalized.split("where", maxsplit=1)[1]
    assert "r.report_date" not in where_clause
    assert "embedding is not null" not in where_clause
    assert params == (
        ["wanbao", "zongbao"],
        feedback_compiled_date - timedelta(days=lookback_days),
        feedback_compiled_date,
    )
    assert "'wanbao'" not in normalized and "'zongbao'" not in normalized

    window_start, window_end = params[1:]
    wanbao_same_report_date = {
        "report_type": "wanbao",
        "report_date": feedback_report_date,
        "compiled_date": feedback_compiled_date,
    }
    zongbao_same_report_date = {
        "report_type": "zongbao",
        "report_date": feedback_report_date,
        "compiled_date": feedback_report_date,
    }

    assert window_start <= wanbao_same_report_date["compiled_date"] <= window_end
    assert not (
        window_start <= zongbao_same_report_date["compiled_date"] <= window_end
    )
    assert window_start <= feedback_compiled_date - timedelta(days=7) <= window_end
    assert not (
        window_start
        <= feedback_compiled_date - timedelta(days=8)
        <= window_end
    )


def test_item_duplicate_summaries_derive_all_match_states() -> None:
    unmatched_id = "00000000-0000-0000-0000-000000000000"
    suspected_id = "11111111-1111-1111-1111-111111111111"
    submitted_id = "22222222-2222-2222-2222-222222222222"
    dismissed_id = "33333333-3333-3333-3333-333333333333"
    deterministic_id = "44444444-4444-4444-4444-444444444444"
    cursor = FakeCursor(
        rows=[
            {
                "item_id": suspected_id,
                "status": "suspected",
                "decidable": True,
                "decision": None,
                "top_similarity": 0.87,
                "match_count": 2,
            },
            {
                "item_id": submitted_id,
                "status": "submitted",
                "decidable": True,
                "decision": "submitted",
                "top_similarity": 0.88,
                "match_count": 1,
            },
            {
                "item_id": dismissed_id,
                "status": "dismissed",
                "decidable": True,
                "decision": "not_submitted",
                "top_similarity": 0.89,
                "match_count": 1,
            },
            {
                "item_id": deterministic_id,
                "status": "submitted",
                "decidable": False,
                "decision": None,
                "top_similarity": 1,
                "match_count": 2,
            },
        ]
    )

    summaries = (
        db_postgres_submission_archive.fetch_item_duplicate_match_summaries(
            cursor,
            [
                unmatched_id,
                suspected_id,
                submitted_id,
                dismissed_id,
                deterministic_id,
            ],
        )
    )

    assert unmatched_id not in summaries
    assert summaries[suspected_id] == {
        "status": "suspected",
        "decidable": True,
        "decision": None,
        "top_similarity": 0.87,
        "count": 2,
    }
    assert summaries[submitted_id]["status"] == "submitted"
    assert summaries[submitted_id]["decision"] == "submitted"
    assert summaries[dismissed_id]["status"] == "dismissed"
    assert summaries[dismissed_id]["decision"] == "not_submitted"
    assert summaries[deterministic_id]["decidable"] is False
    assert summaries[deterministic_id]["decision"] is None
    normalized_query = " ".join(cursor.calls[0][0].split())
    # 从条目表出发 LEFT JOIN：无命中但已人工确认的条目也要能返回摘要，
    # 由 having 过滤「无命中且无判定」的条目
    assert (
        "from submitted_report_items i "
        "left join submission_item_duplicate_matches m on m.item_id = i.id"
    ) in normalized_query
    assert (
        "having count(m.id) > 0 or i.prior_match_decision is not null"
    ) in normalized_query
    assert "count(m.id) as match_count" in normalized_query
    assert "i.prior_match_decision = 'submitted'" in normalized_query
    assert "i.prior_match_decision = 'not_submitted'" in normalized_query
    assert normalized_query.index(
        "then 'submitted'"
    ) < normalized_query.index("i.prior_match_decision")
    assert "then 'dismissed'" in normalized_query
    assert "as decidable" in normalized_query
    assert "as decision" in normalized_query


def test_set_item_prior_match_decision_writes_and_returns_refreshed_state() -> None:
    item_id = "11111111-1111-1111-1111-111111111111"
    cursor = FakeCursor(
        fetchone_rows=[
            {"id": item_id},
            {"report_type": "feedback", "prior_match_completed_at": "now"},
        ],
        fetchall_rows=[
            [
                {
                    "item_id": item_id,
                    "status": "suspected",
                    "decidable": True,
                    "decision": None,
                    "top_similarity": 0.87,
                    "match_count": 2,
                }
            ],
            [
                {
                    "item_id": item_id,
                    "status": "submitted",
                    "decidable": True,
                    "decision": "submitted",
                    "top_similarity": 0.87,
                    "match_count": 2,
                }
            ],
        ],
    )

    result = db_postgres_submission_archive.set_item_prior_match_decision(
        cursor,
        item_id=item_id,
        decision="submitted",
        actor_user_id="55555555-5555-5555-5555-555555555555",
    )

    assert result["state"] == "updated"
    assert result["prior_match"] is not None
    assert result["prior_match"]["status"] == "submitted"
    update_query, params = cursor.calls[3]
    assert "prior_match_decision = %s" in update_query
    assert "prior_match_decided_by = case" in update_query
    assert "prior_match_decided_at = case" in update_query
    assert params == (
        "submitted",
        "submitted",
        "55555555-5555-5555-5555-555555555555",
        "submitted",
        item_id,
    )


def test_set_item_prior_match_decision_can_dismiss_and_revoke() -> None:
    item_id = "11111111-1111-1111-1111-111111111111"
    actor_id = "55555555-5555-5555-5555-555555555555"
    dismissed_cursor = FakeCursor(
        fetchone_rows=[
            {"id": item_id},
            {"report_type": "feedback", "prior_match_completed_at": "now"},
        ],
        fetchall_rows=[
            [
                {
                    "item_id": item_id,
                    "status": "suspected",
                    "decidable": True,
                    "decision": None,
                    "top_similarity": 0.87,
                    "match_count": 1,
                }
            ],
            [
                {
                    "item_id": item_id,
                    "status": "dismissed",
                    "decidable": True,
                    "decision": "not_submitted",
                    "top_similarity": 0.87,
                    "match_count": 1,
                }
            ],
        ],
    )
    revoked_cursor = FakeCursor(
        fetchone_rows=[
            {"id": item_id},
            {"report_type": "feedback", "prior_match_completed_at": "now"},
        ],
        fetchall_rows=[
            [
                {
                    "item_id": item_id,
                    "status": "dismissed",
                    "decidable": True,
                    "decision": "not_submitted",
                    "top_similarity": 0.87,
                    "match_count": 1,
                }
            ],
            [
                {
                    "item_id": item_id,
                    "status": "suspected",
                    "decidable": True,
                    "decision": None,
                    "top_similarity": 0.87,
                    "match_count": 1,
                }
            ],
        ],
    )

    dismissed = db_postgres_submission_archive.set_item_prior_match_decision(
        dismissed_cursor,
        item_id=item_id,
        decision="not_submitted",
        actor_user_id=actor_id,
    )
    revoked = db_postgres_submission_archive.set_item_prior_match_decision(
        revoked_cursor,
        item_id=item_id,
        decision=None,
        actor_user_id=actor_id,
    )

    assert dismissed["prior_match"] is not None
    assert dismissed["prior_match"]["status"] == "dismissed"
    assert revoked["prior_match"] is not None
    assert revoked["prior_match"]["status"] == "suspected"
    assert revoked_cursor.calls[3][1] == (None, None, actor_id, None, item_id)


def test_set_item_prior_match_decision_rejects_missing_or_not_decidable() -> None:
    item_id = "11111111-1111-1111-1111-111111111111"
    missing_cursor = FakeCursor(fetchone_rows=[None])
    deterministic_cursor = FakeCursor(
        fetchone_rows=[
            {"id": item_id},
            {"report_type": "feedback", "prior_match_completed_at": "now"},
        ],
        fetchall_rows=[
            [
                {
                    "item_id": item_id,
                    "status": "submitted",
                    "decidable": False,
                    "decision": None,
                    "top_similarity": 1,
                    "match_count": 1,
                }
            ]
        ],
    )

    missing = db_postgres_submission_archive.set_item_prior_match_decision(
        missing_cursor,
        item_id=item_id,
        decision="submitted",
        actor_user_id="actor-id",
    )
    deterministic = db_postgres_submission_archive.set_item_prior_match_decision(
        deterministic_cursor,
        item_id=item_id,
        decision="not_submitted",
        actor_user_id="actor-id",
    )

    assert missing == {"state": "not_found", "prior_match": None, "link": None}
    assert deterministic["state"] == "not_decidable"
    assert deterministic["prior_match"]["decidable"] is False
    assert len(missing_cursor.calls) == 1
    assert len(deterministic_cursor.calls) == 3


def test_set_item_prior_match_decision_rejects_non_feedback_or_pending_report() -> None:
    item_id = "11111111-1111-1111-1111-111111111111"
    completed_summary = [
        {
            "item_id": item_id,
            "status": "suspected",
            "decidable": True,
            "decision": None,
            "top_similarity": 0.8,
            "match_count": 1,
        }
    ]
    zongbao_cursor = FakeCursor(
        fetchone_rows=[
            {"id": item_id},
            {"report_type": "zongbao", "prior_match_completed_at": "now"},
        ],
        fetchall_rows=[completed_summary],
    )
    pending_cursor = FakeCursor(
        fetchone_rows=[
            {"id": item_id},
            {"report_type": "feedback", "prior_match_completed_at": None},
        ],
        fetchall_rows=[completed_summary],
    )

    zongbao = db_postgres_submission_archive.set_item_prior_match_decision(
        zongbao_cursor,
        item_id=item_id,
        decision="submitted",
        actor_user_id="actor-id",
    )
    pending = db_postgres_submission_archive.set_item_prior_match_decision(
        pending_cursor,
        item_id=item_id,
        decision="submitted",
        actor_user_id="actor-id",
    )

    # 综报/晚报条目本身就是报送物；判定进行中时命中尚未落库，两者都不可判
    assert zongbao == {"state": "not_decidable", "prior_match": None, "link": None}
    assert pending == {"state": "not_decidable", "prior_match": None, "link": None}
    # 报告校验不过就不该继续查摘要、更不该执行 update
    assert len(zongbao_cursor.calls) == 2
    assert len(pending_cursor.calls) == 2


def test_set_item_prior_match_decision_marks_unmatched_item_as_submitted() -> None:
    item_id = "11111111-1111-1111-1111-111111111111"
    actor_id = "55555555-5555-5555-5555-555555555555"
    cursor = FakeCursor(
        fetchone_rows=[
            {"id": item_id},
            {"report_type": "feedback", "prior_match_completed_at": "now"},
        ],
        fetchall_rows=[
            [],
            [
                {
                    "item_id": item_id,
                    "status": "submitted",
                    "decidable": True,
                    "decision": "submitted",
                    "top_similarity": None,
                    "match_count": 0,
                }
            ],
        ],
    )

    result = db_postgres_submission_archive.set_item_prior_match_decision(
        cursor,
        item_id=item_id,
        decision="submitted",
        actor_user_id=actor_id,
    )

    # 无命中条目允许人工确认已报送（自动匹配因标题正文被改而漏判的兜底）
    assert result["state"] == "updated"
    assert result["prior_match"] == {
        "status": "submitted",
        "decidable": True,
        "decision": "submitted",
        "top_similarity": None,
        "count": 0,
    }
    assert "update submitted_report_items" in cursor.calls[3][0]
    assert cursor.calls[3][1] == ("submitted", "submitted", actor_id, "submitted", item_id)


def test_set_item_prior_match_decision_rejects_dismissal_without_matches() -> None:
    item_id = "11111111-1111-1111-1111-111111111111"
    cursor = FakeCursor(
        fetchone_rows=[
            {"id": item_id},
            {"report_type": "feedback", "prior_match_completed_at": "now"},
        ],
        fetchall_rows=[[]],
    )

    result = db_postgres_submission_archive.set_item_prior_match_decision(
        cursor,
        item_id=item_id,
        decision="not_submitted",
        actor_user_id="actor-id",
    )

    # 无命中条目默认就是未报送，「不是同一条」无从谈起
    assert result == {"state": "not_decidable", "prior_match": None, "link": None}
    assert len(cursor.calls) == 3


def test_set_item_prior_match_decision_revokes_unmatched_confirmation() -> None:
    item_id = "11111111-1111-1111-1111-111111111111"
    cursor = FakeCursor(
        fetchone_rows=[
            {"id": item_id},
            {"report_type": "feedback", "prior_match_completed_at": "now"},
        ],
        fetchall_rows=[[], []],
    )

    result = db_postgres_submission_archive.set_item_prior_match_decision(
        cursor,
        item_id=item_id,
        decision=None,
        actor_user_id="actor-id",
    )

    # 撤销无命中条目的确认后摘要合法地消失：无命中且无判定 → 无 prior_match
    assert result == {"state": "updated", "prior_match": None, "link": None}
    assert len(cursor.calls) == 5


def test_replace_item_duplicate_matches_deletes_then_inserts() -> None:
    cursor = FakeCursor()

    inserted = db_postgres_submission_archive.replace_item_duplicate_matches(
        cursor,
        item_ids=["11111111-1111-1111-1111-111111111111"],
        matches=[
            {
                "item_id": "11111111-1111-1111-1111-111111111111",
                "prior_item_id": "22222222-2222-2222-2222-222222222222",
                "similarity": 1.0,
                "match_method": "title_hash",
            }
        ],
    )

    assert inserted == 1
    assert "delete from submission_item_duplicate_matches" in cursor.calls[0][0]
    assert "insert into submission_item_duplicate_matches" in cursor.calls[1][0]


def test_replacing_vector_matches_preserves_not_submitted_decision() -> None:
    item_id = "11111111-1111-1111-1111-111111111111"
    prior_item_id = "22222222-2222-2222-2222-222222222222"

    class StatefulCursor:
        def __init__(self) -> None:
            self.decision: Optional[str] = None
            self.decided_by: Optional[str] = None
            self.decided_at = False
            self.matches = [
                {
                    "item_id": item_id,
                    "prior_item_id": prior_item_id,
                    "similarity": 0.87,
                    "match_method": "vector",
                }
            ]
            self.fetchone_value: Optional[dict[str, Any]] = None
            self.fetchall_value: list[dict[str, Any]] = []
            self.rowcount = 0

        def execute(self, query: str, params: tuple[Any, ...]) -> None:
            normalized = " ".join(query.split())
            if normalized.startswith("select id from submitted_report_items"):
                self.fetchone_value = {"id": item_id}
                return
            if "join submitted_reports r on r.id = i.report_id" in normalized:
                self.fetchone_value = {
                    "report_type": "feedback",
                    "prior_match_completed_at": "now",
                }
                return
            if "submission_item_duplicate_matches m" in normalized:
                if not self.matches:
                    self.fetchall_value = []
                    return
                deterministic = any(
                    match["match_method"] in {"article", "title_hash"}
                    for match in self.matches
                )
                decision = None if deterministic else self.decision
                status = "submitted" if deterministic else "suspected"
                if decision == "submitted":
                    status = "submitted"
                elif decision == "not_submitted":
                    status = "dismissed"
                self.fetchall_value = [
                    {
                        "item_id": item_id,
                        "status": status,
                        "decidable": not deterministic,
                        "decision": decision,
                        "top_similarity": max(
                            float(match["similarity"])
                            for match in self.matches
                        ),
                        "match_count": len(self.matches),
                    }
                ]
                return
            if normalized.startswith("update submitted_report_items"):
                self.decision = params[0]
                self.decided_by = params[2] if self.decision else None
                self.decided_at = self.decision is not None
                return
            if normalized.startswith("delete from submission_item_duplicate_matches"):
                self.matches = []
                return
            if normalized.startswith("insert into submission_item_duplicate_matches"):
                self.matches.append(
                    {
                        "item_id": params[0],
                        "prior_item_id": params[1],
                        "similarity": params[2],
                        "match_method": params[3],
                    }
                )

        def fetchone(self) -> Optional[dict[str, Any]]:
            return self.fetchone_value

        def fetchall(self) -> list[dict[str, Any]]:
            return self.fetchall_value

    cursor = StatefulCursor()

    decided = db_postgres_submission_archive.set_item_prior_match_decision(
        cursor,
        item_id=item_id,
        decision="not_submitted",
        actor_user_id="55555555-5555-5555-5555-555555555555",
    )
    db_postgres_submission_archive.replace_item_duplicate_matches(
        cursor,
        item_ids=[item_id],
        matches=[
            {
                "item_id": item_id,
                "prior_item_id": prior_item_id,
                "similarity": 0.87,
                "match_method": "vector",
            }
        ],
    )
    rebuilt = db_postgres_submission_archive.fetch_item_duplicate_match_summaries(
        cursor,
        [item_id],
    )

    assert decided["prior_match"] is not None
    assert decided["prior_match"]["status"] == "dismissed"
    assert cursor.decision == "not_submitted"
    assert cursor.decided_by == "55555555-5555-5555-5555-555555555555"
    assert cursor.decided_at is True
    assert rebuilt[item_id]["status"] == "dismissed"
    assert rebuilt[item_id]["decision"] == "not_submitted"


def test_fetch_item_duplicate_match_details_returns_report_metadata() -> None:
    cursor = FakeCursor(
        [
            {
                "prior_item_id": "22222222-2222-2222-2222-222222222222",
                "title": "更早条目",
                "body": "正文",
                "source": "北京日报",
                "report_type": "zongbao",
                "report_date": date(2026, 8, 31),
                "issue_no": "第10期",
                "similarity": 0.96,
                "match_method": "vector",
            }
        ]
    )

    rows = db_postgres_submission_archive.fetch_item_duplicate_match_details(
        cursor,
        "11111111-1111-1111-1111-111111111111",
    )

    assert rows[0]["issue_no"] == "第10期"
    assert rows[0]["similarity"] == 0.96
    assert rows[0]["match_method"] == "vector"


def _create_temp_archive_search_tables(cur: psycopg.Cursor) -> None:
    for table in ("submitted_reports", "submitted_report_items"):
        cur.execute(
            f"CREATE TEMP TABLE {table} "
            f"(LIKE public.{table} INCLUDING DEFAULTS) ON COMMIT DROP"
        )


def _seed_archive_search_items(cur: psycopg.Cursor) -> None:
    report_id = "11111111-1111-1111-1111-111111111111"
    cur.execute(
        """
        INSERT INTO submitted_reports (
            id, report_type, report_date, compiled_date, pasted_text
        )
        VALUES (%s, 'zongbao', %s, %s, 'pasted')
        """,
        (report_id, date(2026, 9, 1), date(2026, 9, 1)),
    )
    cur.executemany(
        """
        INSERT INTO submitted_report_items (
            report_id,
            order_index,
            title,
            body,
            source,
            urls,
            norm_title,
            norm_title_hash,
            link_status
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'unmatched')
        """,
        [
            (report_id, 0, "双减政策落地", "课后服务全面铺开", "北京日报", ["https://xhslink.cn/o/test"], "双减政策落地", "h1"),
            (report_id, 1, "校园活动合集", "义务教育阶段细则", "市教委", [], "校园活动合集", "h2"),
            (report_id, 2, "abc", "普通正文", None, [], "abc", "h3"),
            (report_id, 3, "a_c", "下划线标题", None, [], "a_c", "h4"),
            (report_id, 4, "数字标题", "增长1000", None, [], "数字标题", "h5"),
            (report_id, 5, "涨幅百分号", "利润100%", None, [], "涨幅百分号", "h6"),
            (report_id, 6, "路径 a\\b 条目", "反斜杠正文", None, [], "路径 a\\b 条目", "h7"),
        ],
    )


def _search_archive_items(
    cur: psycopg.Cursor,
    terms: list[str],
) -> list[dict[str, Any]]:
    return db_postgres_submission_archive.search_items(cur, terms=terms, limit=50)


def _archive_search_fixture(cur: psycopg.Cursor) -> None:
    _create_temp_archive_search_tables(cur)
    _seed_archive_search_items(cur)


def test_archive_search_matches_terms_across_fields_with_real_sql() -> None:
    settings = get_settings()
    with psycopg.connect(
        host=settings.db_host,
        port=settings.db_port,
        user=settings.db_user,
        password=settings.db_password,
        dbname=settings.db_name,
        autocommit=False,
        row_factory=dict_row,
    ) as conn:
        with conn.cursor() as cur:
            _archive_search_fixture(cur)

            # 两个词分别在标题和正文
            titles = [row["title"] for row in _search_archive_items(cur, ["双减", "课后"])]
            assert titles == ["双减政策落地"]

            # 一个词在正文、另一个词在来源
            titles = [
                row["title"] for row in _search_archive_items(cur, ["义务教育", "市教委"])
            ]
            assert titles == ["校园活动合集"]

            # 只含其中一个词 → 不命中
            assert _search_archive_items(cur, ["双减", "义务教育"]) == []

            # 单词检索行为不变：标题/正文/来源任一命中
            assert [
                row["title"] for row in _search_archive_items(cur, ["双减"])
            ] == ["双减政策落地"]
            assert [
                row["title"] for row in _search_archive_items(cur, ["市教委"])
            ] == ["校园活动合集"]

            # urls 必须随检索结果返回：检索抽屉把重点关注舆情等条目的原帖地址
            # 渲染成可点击外链，SELECT 漏掉 urls 时页面就只剩来源名。
            rows = _search_archive_items(cur, ["双减"])
            assert rows[0]["urls"] == ["https://xhslink.cn/o/test"]


def test_archive_search_matches_like_wildcards_literally_with_real_sql() -> None:
    settings = get_settings()
    with psycopg.connect(
        host=settings.db_host,
        port=settings.db_port,
        user=settings.db_user,
        password=settings.db_password,
        dbname=settings.db_name,
        autocommit=False,
        row_factory=dict_row,
    ) as conn:
        with conn.cursor() as cur:
            _archive_search_fixture(cur)

            # a_c 按字面匹配，不再把 _ 当「任意单字符」命中 abc
            assert [
                row["title"] for row in _search_archive_items(cur, ["a_c"])
            ] == ["a_c"]
            assert [
                row["title"] for row in _search_archive_items(cur, ["abc"])
            ] == ["abc"]

            # 100% 按字面匹配，不命中 1000
            assert [
                row["title"] for row in _search_archive_items(cur, ["100%"])
            ] == ["涨幅百分号"]
            assert [
                row["title"] for row in _search_archive_items(cur, ["1000"])
            ] == ["数字标题"]

            # 转义在多词下同样生效
            assert [
                row["title"] for row in _search_archive_items(cur, ["a_c", "下划线"])
            ] == ["a_c"]


def test_archive_search_matches_backslash_literally_with_real_sql() -> None:
    settings = get_settings()
    with psycopg.connect(
        host=settings.db_host,
        port=settings.db_port,
        user=settings.db_user,
        password=settings.db_password,
        dbname=settings.db_name,
        autocommit=False,
        row_factory=dict_row,
    ) as conn:
        with conn.cursor() as cur:
            _archive_search_fixture(cur)

            # 反斜杠是 LIKE 的默认转义符：检索 a\b 只命中字面含 a\b 的文本，
            # 不得因转义符被吞而退化成 %ab% 之类命中 abc
            assert [
                row["title"] for row in _search_archive_items(cur, ["a\\b"])
            ] == ["路径 a\\b 条目"]


def test_manual_link_candidates_require_every_term_with_real_sql() -> None:
    settings = get_settings()
    with psycopg.connect(
        host=settings.db_host,
        port=settings.db_port,
        user=settings.db_user,
        password=settings.db_password,
        dbname=settings.db_name,
        autocommit=False,
        row_factory=dict_row,
    ) as conn:
        with conn.cursor() as cur:
            for table in (
                "submitted_reports",
                "submitted_report_items",
                "news_summaries",
            ):
                cur.execute(
                    f"CREATE TEMP TABLE {table} "
                    f"(LIKE public.{table} INCLUDING DEFAULTS) ON COMMIT DROP"
                )
            report_id = "11111111-1111-1111-1111-111111111111"
            item_id = "22222222-2222-2222-2222-222222222222"
            created_at = datetime(2026, 9, 1, tzinfo=timezone.utc)
            cur.execute(
                """
                INSERT INTO submitted_reports (
                    id, report_type, report_date, compiled_date, pasted_text
                )
                VALUES (%s, 'zongbao', %s, %s, 'pasted')
                """,
                (report_id, date(2026, 9, 1), date(2026, 9, 1)),
            )
            cur.execute(
                """
                INSERT INTO submitted_report_items (
                    id, report_id, order_index, title, body,
                    norm_title, norm_title_hash, link_status
                )
                VALUES (%s, %s, 0, '存档条目', '存档正文', '存档条目', 'hash-1', 'unmatched')
                """,
                (item_id, report_id),
            )
            cur.executemany(
                """
                INSERT INTO news_summaries (article_id, title, llm_summary, created_at)
                VALUES (%s, %s, %s, %s)
                """,
                [
                    ("n1", "教育政策发布会", "本市教育政策解读", created_at),
                    ("n2", "教育动态", None, created_at),
                    ("n3", "其他新闻", "政策解读", created_at),
                    ("n4", "a%b", None, created_at),
                    ("n5", "aXb", None, created_at),
                ],
            )

            result = db_postgres_submission_archive.fetch_manual_link_candidates(
                cur,
                item_id=item_id,
                terms=["教育", "政策"],
                window_days=15,
                limit=20,
                offset=0,
            )
            assert result is not None
            assert [row["article_id"] for row in result["items"]] == ["n1"]

            # 单词检索行为不变：标题或摘要任一命中
            result = db_postgres_submission_archive.fetch_manual_link_candidates(
                cur,
                item_id=item_id,
                terms=["政策"],
                window_days=15,
                limit=20,
                offset=0,
            )
            assert result is not None
            assert {row["article_id"] for row in result["items"]} == {"n1", "n3"}

            # 通配符按字面匹配：% 不当通配符用
            result = db_postgres_submission_archive.fetch_manual_link_candidates(
                cur,
                item_id=item_id,
                terms=["a%b"],
                window_days=15,
                limit=20,
                offset=0,
            )
            assert result is not None
            assert [row["article_id"] for row in result["items"]] == ["n4"]
