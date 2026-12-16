"""反馈条目判定为已报送后，从命中的更早条目带回原文回链（真实 Postgres）。"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime, timezone
from typing import Any, Optional

import psycopg
import pytest
from psycopg.rows import dict_row

from src.adapters import db_postgres_submission_archive
from src.config import get_settings

_ZONGBAO_REPORT = "10000000-0000-0000-0000-000000000001"
_FEEDBACK_REPORT = "10000000-0000-0000-0000-000000000002"
_ACTOR = "90000000-0000-0000-0000-000000000009"
_OTHER_USER = "90000000-0000-0000-0000-000000000008"


def _uuid(index: int) -> str:
    return f"20000000-0000-0000-0000-{index:012d}"


@pytest.fixture
def cur() -> Iterator[psycopg.Cursor]:
    settings = get_settings()
    try:
        conn = psycopg.connect(
            host=settings.db_host,
            port=settings.db_port,
            user=settings.db_user,
            password=settings.db_password,
            dbname=settings.db_name,
            autocommit=False,
            row_factory=dict_row,
            connect_timeout=5,
        )
    except psycopg.OperationalError as exc:
        pytest.skip(f"Postgres unavailable: {exc}")
    with conn:
        with conn.cursor() as cursor:
            for table in (
                "submitted_reports",
                "submitted_report_items",
                "submission_item_duplicate_matches",
            ):
                cursor.execute(
                    f"CREATE TEMP TABLE {table} "
                    f"(LIKE public.{table} INCLUDING DEFAULTS) ON COMMIT DROP"
                )
            cursor.execute(
                """
                INSERT INTO submitted_reports (
                    id, report_type, report_date, compiled_date, pasted_text,
                    prior_match_completed_at
                )
                VALUES
                    (%s, 'zongbao', %s, %s, 'pasted', null),
                    (%s, 'feedback', %s, %s, 'pasted', now())
                """,
                (
                    _ZONGBAO_REPORT,
                    date(2026, 12, 10),
                    date(2026, 12, 10),
                    _FEEDBACK_REPORT,
                    date(2026, 12, 15),
                    date(2026, 12, 15),
                ),
            )
            yield cursor
            conn.rollback()


def _item(
    cur: psycopg.Cursor,
    item_id: str,
    *,
    report_id: str,
    link_status: str,
    article_id: Optional[str] = None,
    best_candidate_article_id: Optional[str] = None,
    link_decided_by: Optional[str] = None,
    prior_match_decision: Optional[str] = None,
) -> None:
    cur.execute(
        """
        INSERT INTO submitted_report_items (
            id, report_id, order_index, title, body, norm_title,
            norm_title_hash, article_id, link_status,
            best_candidate_article_id, link_decided_by, link_matched_at,
            prior_match_decision
        )
        VALUES (%s, %s, 0, 'title', 'body', 'title', %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            item_id,
            report_id,
            f"hash-{item_id}",
            article_id,
            link_status,
            best_candidate_article_id,
            link_decided_by,
            (
                datetime(2026, 12, 10, tzinfo=timezone.utc)
                if link_status == "matched"
                else None
            ),
            prior_match_decision,
        ),
    )


def _prior(
    cur: psycopg.Cursor,
    item_id: str,
    *,
    article_id: Optional[str],
) -> None:
    _item(
        cur,
        item_id,
        report_id=_ZONGBAO_REPORT,
        link_status="matched" if article_id else "unmatched",
        article_id=article_id,
    )


def _feedback(cur: psycopg.Cursor, item_id: str, **kwargs: Any) -> None:
    _item(cur, item_id, report_id=_FEEDBACK_REPORT, **kwargs)


def _match(
    cur: psycopg.Cursor,
    item_id: str,
    prior_item_id: str,
    *,
    method: str,
    similarity: float = 1.0,
) -> None:
    cur.execute(
        """
        INSERT INTO submission_item_duplicate_matches (
            item_id, prior_item_id, similarity, match_method
        )
        VALUES (%s, %s, %s, %s)
        """,
        (item_id, prior_item_id, similarity, method),
    )


def _link_state(cur: psycopg.Cursor, item_id: str) -> dict[str, Any]:
    cur.execute(
        """
        select article_id, link_status, link_decided_by
        from submitted_report_items
        where id = %s
        """,
        (item_id,),
    )
    row = cur.fetchone()
    assert row is not None
    return {
        "article_id": row["article_id"],
        "link_status": row["link_status"],
        "link_decided_by": (
            str(row["link_decided_by"]) if row["link_decided_by"] else None
        ),
    }


def test_title_hash_match_inherits_prior_article_for_unlinked_items(
    cur: psycopg.Cursor,
) -> None:
    prior = _uuid(1)
    unmatched = _uuid(2)
    pending = _uuid(3)
    _prior(cur, prior, article_id="article-prior")
    _feedback(cur, unmatched, link_status="unmatched")
    _feedback(
        cur,
        pending,
        link_status="pending",
        best_candidate_article_id="article-other",
    )
    _match(cur, unmatched, prior, method="title_hash")
    _match(cur, pending, prior, method="title_hash")

    rows = db_postgres_submission_archive.inherit_prior_item_links(
        cur,
        item_ids=[unmatched, pending],
    )

    assert sorted(str(row["id"]) for row in rows) == [unmatched, pending]
    assert all(row["link_matched_at"] is not None for row in rows)
    for item_id in (unmatched, pending):
        assert _link_state(cur, item_id) == {
            "article_id": "article-prior",
            "link_status": "matched",
            "link_decided_by": None,
        }


def test_suspected_vector_match_does_not_inherit_until_confirmed(
    cur: psycopg.Cursor,
) -> None:
    prior = _uuid(1)
    item = _uuid(2)
    _prior(cur, prior, article_id="article-prior")
    _feedback(cur, item, link_status="unmatched")
    _match(cur, item, prior, method="vector", similarity=0.88)

    untouched = db_postgres_submission_archive.inherit_prior_item_links(
        cur,
        item_ids=[item],
    )
    assert untouched == []
    assert _link_state(cur, item)["link_status"] == "unmatched"

    result = db_postgres_submission_archive.set_item_prior_match_decision(
        cur,
        item_id=item,
        decision="submitted",
        actor_user_id=_ACTOR,
    )

    assert result["state"] == "updated"
    assert result["prior_match"] is not None
    assert result["prior_match"]["status"] == "submitted"
    assert result["link"] is not None
    assert str(result["link"]["id"]) == item
    assert result["link"]["article_id"] == "article-prior"
    assert result["link"]["link_status"] == "matched"
    assert _link_state(cur, item) == {
        "article_id": "article-prior",
        "link_status": "matched",
        "link_decided_by": _ACTOR,
    }


def test_dismissing_or_revoking_does_not_inherit(cur: psycopg.Cursor) -> None:
    prior = _uuid(1)
    item = _uuid(2)
    _prior(cur, prior, article_id="article-prior")
    _feedback(cur, item, link_status="unmatched")
    _match(cur, item, prior, method="vector", similarity=0.88)

    for decision in ("not_submitted", None):
        result = db_postgres_submission_archive.set_item_prior_match_decision(
            cur,
            item_id=item,
            decision=decision,
            actor_user_id=_ACTOR,
        )
        assert result["state"] == "updated"
        assert result["link"] is None
    assert _link_state(cur, item)["link_status"] == "unmatched"


def test_existing_or_human_decided_links_are_kept(cur: psycopg.Cursor) -> None:
    prior = _uuid(1)
    matched = _uuid(2)
    unlinked_by_human = _uuid(3)
    rejected_same = _uuid(4)
    rejected_other = _uuid(5)
    _prior(cur, prior, article_id="article-prior")
    _feedback(
        cur,
        matched,
        link_status="matched",
        article_id="article-own",
    )
    _feedback(
        cur,
        unlinked_by_human,
        link_status="unmatched",
        link_decided_by=_OTHER_USER,
    )
    _feedback(
        cur,
        rejected_same,
        link_status="rejected",
        best_candidate_article_id="article-prior",
        link_decided_by=_OTHER_USER,
    )
    _feedback(
        cur,
        rejected_other,
        link_status="rejected",
        best_candidate_article_id="article-wrong",
        link_decided_by=_OTHER_USER,
    )
    for item_id in (matched, unlinked_by_human, rejected_same, rejected_other):
        _match(cur, item_id, prior, method="title_hash")

    rows = db_postgres_submission_archive.inherit_prior_item_links(
        cur,
        item_ids=[matched, unlinked_by_human, rejected_same, rejected_other],
    )

    assert [str(row["id"]) for row in rows] == [rejected_other]
    assert _link_state(cur, matched)["article_id"] == "article-own"
    assert _link_state(cur, unlinked_by_human)["link_status"] == "unmatched"
    assert _link_state(cur, rejected_same)["link_status"] == "rejected"
    assert _link_state(cur, rejected_other)["article_id"] == "article-prior"


def test_prefers_deterministic_then_most_similar_linked_prior(
    cur: psycopg.Cursor,
) -> None:
    unlinked_prior = _uuid(1)
    vector_high = _uuid(2)
    title_prior = _uuid(3)
    vector_low = _uuid(4)
    vector_only_item = _uuid(5)
    title_item = _uuid(6)
    _prior(cur, unlinked_prior, article_id=None)
    _prior(cur, vector_high, article_id="article-vector-high")
    _prior(cur, title_prior, article_id="article-title")
    _prior(cur, vector_low, article_id="article-vector-low")
    _feedback(
        cur,
        vector_only_item,
        link_status="unmatched",
        prior_match_decision="submitted",
    )
    _feedback(cur, title_item, link_status="unmatched")
    # 只认确认已报送的向量命中：没原文的更早条目跳过，其余按相似度取最高
    _match(cur, vector_only_item, unlinked_prior, method="vector", similarity=0.99)
    _match(cur, vector_only_item, vector_low, method="vector", similarity=0.86)
    _match(cur, vector_only_item, vector_high, method="vector", similarity=0.93)
    # 确定性命中优先于相似度更高的向量命中
    _match(cur, title_item, vector_high, method="vector", similarity=0.97)
    _match(cur, title_item, title_prior, method="title_hash")

    db_postgres_submission_archive.inherit_prior_item_links(
        cur,
        item_ids=[vector_only_item, title_item],
    )

    assert _link_state(cur, vector_only_item)["article_id"] == "article-vector-high"
    assert _link_state(cur, title_item)["article_id"] == "article-title"


def test_no_inheritance_when_prior_has_no_original(cur: psycopg.Cursor) -> None:
    prior = _uuid(1)
    item = _uuid(2)
    _prior(cur, prior, article_id=None)
    _feedback(cur, item, link_status="unmatched")
    _match(cur, item, prior, method="title_hash")

    assert (
        db_postgres_submission_archive.inherit_prior_item_links(
            cur,
            item_ids=[item],
        )
        == []
    )
    assert db_postgres_submission_archive.inherit_prior_item_links(
        cur,
        item_ids=[],
    ) == []
    assert _link_state(cur, item)["link_status"] == "unmatched"
