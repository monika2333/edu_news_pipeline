from __future__ import annotations

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Json

from src.adapters.db_postgres_process import fetch_primary_articles_for_scoring
from src.config import get_settings


def test_keyword_excluded_rows_are_not_fetched_for_scoring_again() -> None:
    """命中排除词的稿件（分数为空、filtered_out）是终态，不能回到打分队列。

    2026-12-14：它们原本靠 ``OR score IS NULL`` 被反复取回，流水并行小批时
    打分在同一批排除稿上原地打转。其余分数为空的行保持原有的重取行为。
    """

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
            cur.execute(
                "CREATE TEMP TABLE primary_articles "
                "(LIKE public.primary_articles INCLUDING DEFAULTS) ON COMMIT DROP"
            )
            rows = [
                ("pending", "pending", None, {}),
                ("failed", "failed", None, {}),
                (
                    "excluded",
                    "filtered_out",
                    None,
                    {"llm_skipped": True, "skip_reason": "keyword_excluded"},
                ),
                ("empty-content", "filtered_out", None, {}),
                (
                    "bonus-skipped",
                    "filtered_out",
                    None,
                    {"llm_skipped": True, "skip_reason": "keyword_bonus_below_threshold"},
                ),
                ("scored", "scored", 80, {}),
                ("filtered", "filtered_out", 30, {}),
            ]
            cur.executemany(
                """
                INSERT INTO primary_articles (
                    article_id, primary_article_id, status, score, score_details,
                    content_markdown
                )
                VALUES (%s, %s, %s, %s, %s, '正文')
                """,
                [
                    (article_id, article_id, status, score, Json(details))
                    for article_id, status, score, details in rows
                ],
            )

            fetched = fetch_primary_articles_for_scoring(cur, 50)

            assert sorted(item.article_id for item in fetched) == [
                "bonus-skipped",
                "empty-content",
                "failed",
                "pending",
            ]
        conn.rollback()
