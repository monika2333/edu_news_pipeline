from __future__ import annotations

import re
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import Mock
from uuid import UUID

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row
from psycopg.types.json import Json

from src.adapters.db_postgres_article_attribution import (
    RAW_SEARCH_TEXT_EXPRESSION,
    SUMMARY_SEARCH_TEXT_EXPRESSION,
    search_article_attributions,
)
from src.config import get_settings
from src.console import articles_service
from src.console.app import create_app
from src.console.articles_schemas import NewsArticleSearchResponse
from src.console.auth_service import ConsoleUser
from src.console.security import require_console_user


class _CountingCursor:
    def __init__(self, cursor: psycopg.Cursor) -> None:
        self._cursor = cursor
        self.execute_count = 0

    def execute(self, query: str, params: tuple[Any, ...]) -> None:
        self.execute_count += 1
        self._cursor.execute(query, params)

    def fetchall(self) -> list[dict[str, Any]]:
        return self._cursor.fetchall()


def _search(
    cur: psycopg.Cursor,
    terms: list[str],
    *,
    limit: int = 20,
    cursor_ingested_at: datetime | None = None,
    cursor_article_id: str | None = None,
) -> tuple[dict[str, Any], int]:
    counting_cursor = _CountingCursor(cur)
    result = search_article_attributions(
        counting_cursor,
        terms=terms,
        fetched_after=datetime.now(timezone.utc) - timedelta(days=7),
        limit=limit,
        cursor_ingested_at=cursor_ingested_at,
        cursor_article_id=cursor_article_id,
    )
    return result, counting_cursor.execute_count


def _create_temp_search_tables(cur: psycopg.Cursor) -> None:
    for table in (
        "raw_articles",
        "filtered_articles",
        "primary_articles",
        "news_summaries",
        "manual_reviews",
        "shift_reviews",
        "console_users",
        "submitted_reports",
        "submitted_report_items",
        "score_feedbacks",
        "review_events",
    ):
        cur.execute(
            f"CREATE TEMP TABLE {table} "
            f"(LIKE public.{table} INCLUDING DEFAULTS) ON COMMIT DROP"
        )
    cur.execute(
        "ALTER TABLE manual_reviews "
        "ADD COLUMN IF NOT EXISTS owner_user_id uuid NOT NULL"
    )


def _seed_attribution_scenarios(cur: psycopg.Cursor) -> None:
    now = datetime.now(timezone.utc)
    raw_rows = [
        ("attr-keyword", "Keyword Missed", "keywordonly body", now),
        ("attr-relevance", "Relevance Below", "relevanceonly body", now),
        ("attr-importance", "Importance Below", "importanceonly body", now),
        ("attr-not-reviewed", "Not Reviewed", "notreviewedonly body", now),
        ("attr-discarded", "Discarded", "discardedonly body", now),
        ("attr-selected", "Selected Pending Export", "selectedonly body", now),
        ("attr-review-exported", "Review Exported", "reviewexportedonly body", now),
        (
            "attr-dup-primary",
            "Primary Title",
            "sharedterm primary body",
            now - timedelta(minutes=1),
        ),
        ("attr-duplicate", "Matched Duplicate Title", "sharedterm duplicateonly body", now),
        # 仅摘要路径多词场景：原文两个词都没有，llm_summary 两个词都有
        ("attr-summary-multi", "Summary Multi Title", "rawlacksboth 正文", now),
        # ns 与原文不一致的构造：所有词都在 ns 标题/正文里，
        # 但 llm_summary 与原文都不含任何词 → 摘要路径不得命中
        ("attr-ns-mismatch", "原始标题原文", "原始正文内容", now),
        # LIKE 字面匹配场景：通配符与反斜杠都按普通字符处理
        ("attr-lit-underscore", "a_c", "下划线字面正文", now),
        ("attr-lit-abc", "abc", "abc 普通正文", now),
        ("attr-lit-percent", "100%", "百分号字面正文", now),
        ("attr-lit-thousand", "1000", "千增长正文", now),
        ("attr-lit-backslash", "路径 a\\b 标题", "反斜杠字面正文", now),
    ]
    cur.executemany(
        """
        INSERT INTO raw_articles (article_id, title, content_markdown, fetched_at)
        VALUES (%s, %s, %s, %s)
        """,
        raw_rows,
    )
    # 来源检索场景：source 是抓取来源，显式与 llm_source 取不同值；既有种子行
    # 的 source 保持为空，避免影响它们的断言。
    cur.executemany(
        """
        INSERT INTO raw_articles (article_id, title, content_markdown, source, fetched_at)
        VALUES (%s, %s, %s, %s, %s)
        """,
        [
            # 来源词单独命中：标题与正文都不含来源词
            ("attr-src-raw", "来源单独命中标题", "来源单独命中正文", "qianlongsrc", now),
            # bug 最小复现：标题含词 A、正文不含词 B，只有 source 含词 B
            ("attr-src-combo", "全球妇女峰会报道", "正文不含来源词", "qianlongcombo", now),
            # 只在 raw_articles 里存在（没有 news_summaries 行）的文章
            ("attr-src-rawonly", "只有原文行的稿件", "本篇没有摘要行", "qianlongrawonly", now),
            # 摘要路径隔离：原文侧（标题/正文/来源）都不含待检索的两个词
            ("attr-src-summary", "摘要隔离原文标题", "摘要隔离原文正文", "rawsideonly", now),
            # AND 未被破坏：第一篇只有词 A，第二篇只有词 B（词 B 落在 source 里）
            ("attr-and-first", "andalpha 首篇标题", "首篇正文", "firstsrc", now),
            ("attr-and-second", "第二篇标题", "第二篇正文", "andbeta 来源", now),
        ],
    )
    cur.executemany(
        """
        INSERT INTO filtered_articles (article_id, status, primary_article_id)
        VALUES (%s, %s, %s)
        """,
        [
            ("attr-relevance", "pending", None),
            ("attr-importance", "pending", None),
            ("attr-not-reviewed", "pending", None),
            ("attr-discarded", "pending", None),
            ("attr-selected", "pending", None),
            ("attr-review-exported", "pending", None),
            ("attr-dup-primary", "pending", None),
            ("attr-duplicate", "duplicate", "attr-dup-primary"),
        ],
    )
    cur.executemany(
        """
        INSERT INTO primary_articles (
            article_id,
            primary_article_id,
            status,
            score
        )
        VALUES (%s, %s, %s, %s)
        """,
        [
            ("attr-relevance", "attr-relevance", "filtered_out", 12),
            ("attr-importance", "attr-importance", "promoted", 81),
            ("attr-not-reviewed", "attr-not-reviewed", "promoted", 82),
            ("attr-discarded", "attr-discarded", "promoted", 83),
            ("attr-selected", "attr-selected", "promoted", 83),
            ("attr-review-exported", "attr-review-exported", "promoted", 83),
            ("attr-dup-primary", "attr-dup-primary", "promoted", 84),
        ],
    )
    cur.executemany(
        """
        INSERT INTO news_summaries (
            article_id,
            title,
            status,
            score,
            external_importance_status,
            external_importance_score,
            external_importance_raw,
            created_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        [
            (
                "attr-importance",
                "Importance Below",
                "external_filtered",
                81,
                "external_filtered",
                41,
                Json({"prompt_key": "external_positive", "prompt_version": "v1"}),
                now,
            ),
            (
                "attr-not-reviewed",
                "Not Reviewed",
                "ready_for_export",
                82,
                "ready_for_export",
                70,
                None,
                now,
            ),
            (
                "attr-discarded",
                "Discarded",
                "ready_for_export",
                83,
                "ready_for_export",
                71,
                None,
                now,
            ),
            (
                "attr-selected",
                "Selected Pending Export",
                "ready_for_export",
                83,
                "ready_for_export",
                71,
                None,
                now,
            ),
            (
                "attr-review-exported",
                "Review Exported",
                "ready_for_export",
                83,
                "ready_for_export",
                71,
                None,
                now,
            ),
            (
                "attr-dup-primary",
                "Primary Title",
                "ready_for_export",
                84,
                "ready_for_export",
                72,
                None,
                now,
            ),
        ],
    )
    # 仅摘要路径多词场景的 news_summaries 行：真实写入路径（upsert_news_summary）
    # 会把原文正文写进 ns.content_markdown，这里保持与 raw_articles 一致；
    # llm_summary 里的词不会出现在原文或 ns 标题/正文的其余部分。
    cur.execute(
        """
        INSERT INTO news_summaries (
            article_id,
            title,
            llm_summary,
            content_markdown,
            status,
            score,
            external_importance_status,
            external_importance_score,
            external_importance_raw,
            created_at
        )
        VALUES (
            'attr-summary-multi',
            'Summary Multi Title',
            'summaryalpha 补充词',
            'rawlacksboth 正文',
            'ready_for_export',
            75,
            'ready_for_export',
            70,
            NULL,
            %s
        )
        """,
        (now,),
    )
    # ns 与原文不一致的构造行：两个词只存在于 ns 标题/正文，
    # llm_summary 与原文都不含任何词
    cur.execute(
        """
        INSERT INTO news_summaries (
            article_id,
            title,
            llm_summary,
            content_markdown,
            status,
            score,
            external_importance_status,
            external_importance_score,
            external_importance_raw,
            created_at
        )
        VALUES (
            'attr-ns-mismatch',
            'NswordA NswordB 不一致标题',
            '无关总结文本',
            'NswordA NswordB 不一致正文',
            'ready_for_export',
            75,
            'ready_for_export',
            70,
            NULL,
            %s
        )
        """,
        (now,),
    )
    # 来源检索的 news_summaries 行：
    # - attr-src-raw 的摘要侧不含来源词，命中只可能来自 raw_articles.source；
    # - attr-src-summary 的两个词分别只落在 llm_summary 与 ns.source，原文侧
    #   都不含，只有「摘要路径也纳入 source」才会命中。
    cur.execute(
        """
        INSERT INTO news_summaries (
            article_id,
            title,
            llm_summary,
            content_markdown,
            source,
            llm_source,
            status,
            score,
            external_importance_status,
            external_importance_score,
            external_importance_raw,
            created_at
        )
        VALUES
            (
                'attr-src-raw',
                '来源单独命中摘要标题',
                '来源单独命中摘要',
                '来源单独命中摘要正文',
                'othersrc',
                'wrongllmsource',
                'ready_for_export',
                70,
                'ready_for_export',
                70,
                NULL,
                %s
            ),
            (
                'attr-src-summary',
                '摘要隔离摘要标题',
                'summarysrcword 摘要补充',
                '摘要隔离原文正文',
                'summarysrcsource',
                'wrongllmsource',
                'ready_for_export',
                75,
                'ready_for_export',
                70,
                NULL,
                %s
            )
        """,
        (now, now),
    )
    # 评分反馈：attr-importance 的当前评分上下文上有一条「偏低」反馈。
    cur.execute(
        """
        INSERT INTO score_feedbacks (
            article_id,
            feedback_type,
            score_value,
            prompt_key,
            prompt_version,
            notes,
            score_context
        )
        VALUES ('attr-importance', 'too_low', 41, 'external_positive', 'v1', '分数打低了', '{}')
        """
    )
    user_id = UUID("11111111-1111-1111-1111-111111111111")
    shift_id = UUID("22222222-2222-2222-2222-222222222222")
    cur.execute(
        """
        INSERT INTO console_users (
            id,
            username,
            display_name,
            password_hash,
            role
        )
        VALUES (%s, 'editor', 'Test Editor', 'not-a-real-hash', 'admin')
        """,
        (user_id,),
    )
    cur.execute(
        """
        INSERT INTO manual_reviews (
            owner_user_id,
            article_id,
            status,
            decided_by_user_id,
            decided_at
        )
        VALUES (%s, 'attr-discarded', 'discarded', %s, %s)
        """,
        (user_id, user_id, now - timedelta(minutes=2)),
    )
    cur.execute(
        """
        INSERT INTO manual_reviews (
            owner_user_id,
            article_id,
            status,
            decided_by_user_id,
            decided_at
        )
        VALUES (%s, 'attr-selected', 'selected', %s, %s)
        """,
        (user_id, user_id, now - timedelta(minutes=1)),
    )
    cur.execute(
        """
        INSERT INTO manual_reviews (
            owner_user_id,
            article_id,
            status,
            decided_by_user_id,
            decided_at
        )
        VALUES (%s, 'attr-review-exported', 'exported', %s, %s)
        """,
        (user_id, user_id, now - timedelta(seconds=30)),
    )
    cur.execute(
        """
        INSERT INTO shift_reviews (
            shift_id,
            article_id,
            created_by_user_id,
            updated_by_user_id,
            decision,
            decided_at
        )
        VALUES (%s, 'attr-discarded', %s, %s, 'discarded', %s)
        """,
        (shift_id, user_id, user_id, now - timedelta(minutes=3)),
    )
    # 报送存档回链：attr-selected 有一条已确认回链（matched），
    # attr-discarded 只有待确认回链（pending），不算「有存档」。
    report_id = UUID("44444444-4444-4444-4444-444444444444")
    cur.execute(
        """
        INSERT INTO submitted_reports (id, report_type, report_date, compiled_date, pasted_text)
        VALUES (%s, 'zongbao', %s, %s, 'pasted')
        """,
        (report_id, date(2026, 8, 13), date(2026, 8, 13)),
    )
    cur.executemany(
        """
        INSERT INTO submitted_report_items (
            report_id,
            title,
            body,
            source,
            norm_title,
            norm_title_hash,
            article_id,
            link_status
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        [
            (
                report_id,
                "Selected Archive Title",
                "存档正文",
                "测试来源",
                "selected archive title",
                "hash-selected",
                "attr-selected",
                "matched",
            ),
            (
                report_id,
                "Pending Archive Title",
                "待确认正文",
                "测试来源",
                "pending archive title",
                "hash-pending",
                "attr-discarded",
                "pending",
            ),
        ],
    )


def test_full_pipeline_attribution_and_primary_deduplication() -> None:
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
            _create_temp_search_tables(cur)
            _seed_attribution_scenarios(cur)

            keyword, keyword_queries = _search(cur, ["keywordonly"])
            relevance, relevance_queries = _search(cur, ["relevanceonly"])
            importance, importance_queries = _search(cur, ["importanceonly"])
            not_reviewed, not_reviewed_queries = _search(cur, ["notreviewedonly"])
            discarded, discarded_queries = _search(cur, ["discardedonly"])
            selected, selected_queries = _search(cur, ["selectedonly"])
            review_exported, review_exported_queries = _search(cur, ["reviewexportedonly"])
            duplicate, duplicate_queries = _search(cur, ["duplicateonly"])
            same_group, same_group_queries = _search(cur, ["sharedterm"])
            missing, missing_queries = _search(cur, ["absent-everywhere"])

    assert keyword["items"][0]["attribution_level"] == "keyword_missed"
    assert keyword["items"][0]["attribution_ingested_at_source"] == "raw_articles.fetched_at"
    assert relevance["items"][0]["attribution_level"] == "relevance_below"
    assert float(relevance["items"][0]["attribution_relevance_score"]) == 12
    assert importance["items"][0]["attribution_level"] == "importance_below"
    assert float(importance["items"][0]["attribution_importance_score"]) == 41
    # 评分反馈按当前评分上下文（prompt_key + prompt_version）匹配返回
    assert importance["items"][0]["score_feedback_type"] == "too_low"
    assert importance["items"][0]["score_feedback_notes"] == "分数打低了"
    assert not_reviewed["items"][0]["attribution_level"] == "not_reviewed"
    assert not_reviewed["items"][0]["score_feedback_type"] is None

    discarded_item = discarded["items"][0]
    assert discarded_item["attribution_level"] == "discarded"
    assert "attribution_export_batch_dates" not in discarded_item
    assert "attribution_is_fallback" not in discarded_item
    assert {item["workspace"] for item in discarded_item["attribution_manual_decisions"]} == {
        "admin",
        "duty",
    }
    # pending 回链未人工确认，不算「有存档」
    assert discarded_item["archive_links"] == []
    assert any(
        item["workspace"] == "duty" and item["decision"] == "discarded"
        for item in discarded_item["attribution_manual_decisions"]
    )

    selected_item = selected["items"][0]
    assert selected_item["attribution_level"] == "not_reviewed"
    assert selected_item["attribution_manual_decisions"][0]["decision"] == "selected"
    selected_links = selected_item["archive_links"]
    assert len(selected_links) == 1
    assert selected_links[0]["report_type"] == "zongbao"
    assert selected_links[0]["link_status"] == "matched"
    assert selected_links[0]["title"] == "Selected Archive Title"

    review_exported_item = review_exported["items"][0]
    assert review_exported_item["attribution_level"] == "not_reviewed"
    assert review_exported_item["attribution_manual_decisions"][0]["decision"] == "exported"

    duplicate_item = duplicate["items"][0]
    assert duplicate_item["article_id"] == "attr-dup-primary"
    assert duplicate_item["attribution_matched_article_title"] == "Matched Duplicate Title"
    assert same_group["items"][0]["article_id"] == "attr-dup-primary"
    assert same_group["items"][0]["attribution_matched_article_title"] is None
    assert missing == {
        "items": [],
        "limit": 20,
        "has_more": False,
        "next_ingested_at": None,
        "next_article_id": None,
    }
    assert {
        keyword_queries,
        relevance_queries,
        importance_queries,
        not_reviewed_queries,
        discarded_queries,
        selected_queries,
        review_exported_queries,
        duplicate_queries,
        same_group_queries,
        missing_queries,
    } == {1}


class _FakeNewsSummaries:
    def __init__(self) -> None:
        self.kwargs: dict[str, Any] = {}

    def search_with_attribution(self, **kwargs: Any) -> dict[str, Any]:
        self.kwargs = kwargs
        return {
            "items": [
                {
                    "article_id": "raw-only",
                    "title": "Raw only",
                    "score": None,
                    "attribution_level": "keyword_missed",
                    "attribution_ingested_at": datetime(2026, 8, 12, tzinfo=timezone.utc),
                    "attribution_ingested_at_source": "raw_articles.fetched_at",
                    "attribution_relevance_score": 0,
                    "attribution_importance_score": None,
                    "attribution_manual_decisions": [],
                    "attribution_matched_article_title": None,
                    "score_feedback_type": "too_high",
                    "score_feedback_notes": None,
                    "archive_links": [
                        {
                            "item_id": "55555555-5555-5555-5555-555555555555",
                            "report_type": "wanbao",
                            "report_date": "2026-08-12",
                            "link_status": "matched",
                            "title": "晚报存档",
                            "body": "存档正文",
                            "source": "测试来源",
                        }
                    ],
                }
            ],
            "has_more": False,
            "next_ingested_at": None,
            "next_article_id": None,
        }


class _FakeAdapter:
    def __init__(self) -> None:
        self.news_summaries = _FakeNewsSummaries()


def _seed_first_decision_scenarios(cur: psycopg.Cursor) -> tuple[UUID, UUID]:
    """人工复核「首次操作」场景：决定表只存当前状态，首次操作来自审计日志。"""
    now = datetime.now(timezone.utc)
    duty_user = UUID("33333333-3333-3333-3333-333333333333")
    admin_user = UUID("44444444-4444-4444-4444-444444444444")
    shift_id = UUID("55555555-5555-5555-5555-555555555555")
    cur.executemany(
        """
        INSERT INTO console_users (id, username, display_name, password_hash, role)
        VALUES (%s, %s, %s, 'not-a-real-hash', %s)
        """,
        [
            (duty_user, "duty", "值班甲", "duty"),
            (admin_user, "boss", "管理员乙", "admin"),
        ],
    )
    article_ids = [
        "first-kept-later-discarded",
        "first-discarded-later-selected",
        "first-discarded-only",
        "first-admin-import",
    ]
    for article_id in article_ids:
        cur.execute(
            """
            INSERT INTO raw_articles (article_id, title, content_markdown, fetched_at)
            VALUES (%s, %s, %s, %s)
            """,
            (article_id, article_id, f"firstop {article_id}", now - timedelta(days=3)),
        )
        cur.execute(
            """
            INSERT INTO news_summaries (
                article_id, title, llm_summary, content_markdown, status, score,
                external_importance_status, external_importance_score, created_at
            )
            VALUES (%s, %s, '', %s, 'ready_for_export', 80, 'ready_for_export', 80, %s)
            """,
            (article_id, article_id, f"firstop {article_id}", now - timedelta(days=3)),
        )
    # 当前状态：前两篇的值班决定后来都被改过，第三篇首次就放弃。
    current = {
        "first-kept-later-discarded": "discarded",
        "first-discarded-later-selected": "selected",
        "first-discarded-only": "discarded",
    }
    for article_id, decision in current.items():
        cur.execute(
            """
            INSERT INTO shift_reviews (
                shift_id, article_id, created_by_user_id, updated_by_user_id,
                decision, decided_at
            )
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (shift_id, article_id, duty_user, duty_user, decision, now),
        )
    cur.execute(
        """
        INSERT INTO manual_reviews (
            owner_user_id, article_id, status, decided_by_user_id, decided_at
        )
        VALUES (%s, 'first-admin-import', 'discarded', %s, %s)
        """,
        (admin_user, admin_user, now),
    )

    def _event(action, target_type, target_id, actor, before, after, at):
        cur.execute(
            """
            INSERT INTO review_events (
                actor_user_id, action, target_type, target_id,
                before_data, after_data, created_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (
                actor,
                action,
                target_type,
                target_id,
                Json(before) if before is not None else None,
                Json(after),
                at,
            ),
        )

    sid = str(shift_id)

    def _duty_row(article_id: str, decision: str) -> dict[str, Any]:
        return {"shift_id": sid, "article_id": article_id, "decision": decision}

    t0 = now - timedelta(days=2)
    # 第一次批量决定：before 为 null（行还不存在）或 pending，按下标对齐。
    _event(
        "shift_review.decide",
        "shift_review_batch",
        sid,
        duty_user,
        {"items": [None, _duty_row("first-discarded-later-selected", "pending"), None]},
        {
            "items": [
                _duty_row("first-kept-later-discarded", "backup"),
                _duty_row("first-discarded-later-selected", "discarded"),
                _duty_row("first-discarded-only", "discarded"),
            ]
        },
        t0,
    )
    # 之后的改动：备选 → 放弃；放弃 → 恢复待处理 → 采纳。都不该影响首次操作。
    _event(
        "shift_review.decide",
        "shift_review_batch",
        sid,
        duty_user,
        {"items": [_duty_row("first-kept-later-discarded", "backup")]},
        {"items": [_duty_row("first-kept-later-discarded", "discarded")]},
        t0 + timedelta(hours=1),
    )
    _event(
        "shift_review.decide",
        "shift_review_batch",
        sid,
        duty_user,
        {"items": [_duty_row("first-discarded-later-selected", "discarded")]},
        {"items": [_duty_row("first-discarded-later-selected", "pending")]},
        t0 + timedelta(hours=2),
    )
    _event(
        "shift_review.update",
        "shift_review",
        f"{sid}:first-discarded-later-selected",
        duty_user,
        _duty_row("first-discarded-later-selected", "pending"),
        _duty_row("first-discarded-later-selected", "selected"),
        t0 + timedelta(hours=3),
    )
    # 管理员：值班结果导入为采纳（pending → selected），后来自己放弃。
    _event(
        "duty_summary.import",
        "duty_shift",
        sid,
        admin_user,
        {"manual_reviews": [{"article_id": "first-admin-import", "status": "pending"}]},
        {
            "manual_reviews": [{"article_id": "first-admin-import", "status": "selected"}],
            "target_status": "selected",
        },
        t0 + timedelta(hours=4),
    )
    _event(
        "manual_review.decide",
        "manual_review_batch",
        "zongbao",
        admin_user,
        {"items": [{"article_id": "first-admin-import", "status": "selected"}]},
        {"items": [{"article_id": "first-admin-import", "status": "discarded"}]},
        t0 + timedelta(hours=5),
    )
    return duty_user, admin_user


def test_review_step_shows_first_decision_not_final_state() -> None:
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
            _create_temp_search_tables(cur)
            _seed_first_decision_scenarios(cur)
            by_id = {}
            for article_id in (
                "first-kept-later-discarded",
                "first-discarded-later-selected",
                "first-discarded-only",
                "first-admin-import",
            ):
                result, _ = _search(cur, [article_id])
                assert len(result["items"]) == 1
                by_id[article_id] = result["items"][0]

    kept = by_id["first-kept-later-discarded"]
    assert kept["attribution_level"] == "not_reviewed"
    [decision] = kept["attribution_manual_decisions"]
    assert decision["decision"] == "backup"
    assert decision["current_decision"] == "discarded"
    assert decision["actor"] == "值班甲"

    flipped = by_id["first-discarded-later-selected"]
    assert flipped["attribution_level"] == "discarded"
    [decision] = flipped["attribution_manual_decisions"]
    assert decision["decision"] == "discarded"
    assert decision["current_decision"] == "selected"

    only = by_id["first-discarded-only"]
    assert only["attribution_level"] == "discarded"
    assert only["attribution_manual_decisions"][0]["decision"] == "discarded"

    imported = by_id["first-admin-import"]
    assert imported["attribution_level"] == "not_reviewed"
    [decision] = imported["attribution_manual_decisions"]
    assert decision["workspace"] == "admin"
    assert decision["decision"] == "selected"
    assert decision["current_decision"] == "discarded"
    assert decision["actor"] == "管理员乙"


def test_service_preserves_missing_fields_and_zero_scores(monkeypatch) -> None:
    adapter = _FakeAdapter()
    monkeypatch.setattr(articles_service, "_get_adapter_safe", lambda: adapter)

    result = articles_service.search_articles(
        query="raw",
        limit=20,
        lookback_days=45,
    )
    response = NewsArticleSearchResponse.model_validate(result).model_dump()

    assert response["items"][0]["llm_summary"] is None
    assert response["items"][0]["score"] is None
    assert response["items"][0]["attribution"]["relevance_score"] == 0
    assert response["items"][0]["attribution"]["importance_score"] is None
    assert "is_fallback" not in response["items"][0]["attribution"]
    assert "export_batch_dates" not in response["items"][0]["attribution"]
    archive_link = response["items"][0]["archive_links"][0]
    assert archive_link["report_type"] == "wanbao"
    assert archive_link["link_status"] == "matched"
    assert archive_link["report_date"] == date(2026, 8, 12)
    assert response["items"][0]["score_feedback"] == {
        "feedback_type": "too_high",
        "notes": None,
    }
    assert response["lookback_days"] == 45
    assert response["window_start"] == adapter.news_summaries.kwargs["fetched_after"]
    assert response["terms"] == ["raw"]

    default_result = articles_service.search_articles(query="raw")

    assert default_result["lookback_days"] == 30
    assert default_result["window_start"] == adapter.news_summaries.kwargs["fetched_after"]
    assert default_result["terms"] == ["raw"]


def test_service_normalizes_terms_and_rejects_too_many(monkeypatch) -> None:
    adapter = _FakeAdapter()
    monkeypatch.setattr(articles_service, "_get_adapter_safe", lambda: adapter)

    result = articles_service.search_articles(query="  双减　课后  双减 ")

    assert result["terms"] == ["双减", "课后"]
    assert adapter.news_summaries.kwargs["terms"] == ["双减", "课后"]

    with pytest.raises(ValueError, match="检索词最多"):
        articles_service.search_articles(query=" ".join(f"词{i}" for i in range(11)))


def test_service_rejects_blank_query_before_getting_adapter(monkeypatch) -> None:
    def fail_get_adapter():
        raise AssertionError("blank searches must not reach the database adapter")

    monkeypatch.setattr(articles_service, "_get_adapter_safe", fail_get_adapter)

    with pytest.raises(ValueError, match="must not be blank"):
        articles_service.search_articles(query="   ")


def test_adapter_rejects_empty_terms_before_executing_sql() -> None:
    cursor = Mock(spec=psycopg.Cursor)

    with pytest.raises(ValueError, match="must not be empty"):
        search_article_attributions(
            cursor,
            terms=[],
            fetched_after=datetime.now(timezone.utc),
            limit=20,
        )

    cursor.execute.assert_not_called()


def test_summary_search_expression_matches_trigram_index_definition() -> None:
    assert SUMMARY_SEARCH_TEXT_EXPRESSION == (
        "(coalesce(ns.title, '') || ' ' || coalesce(ns.llm_summary, '') || ' ' || "
        "coalesce(ns.content_markdown, '') || ' ' || coalesce(ns.source, ''))"
    )


def test_raw_search_expression_matches_trigram_index_definition() -> None:
    assert RAW_SEARCH_TEXT_EXPRESSION == (
        "(coalesce(ra.title, '') || ' ' || coalesce(ra.content_markdown, '') || ' ' || "
        "coalesce(ra.source, ''))"
    )


def test_adapter_uses_limit_plus_one_without_count_or_offset() -> None:
    cursor = Mock(spec=psycopg.Cursor)
    cursor.fetchall.return_value = []

    result = search_article_attributions(
        cursor,
        terms=["education"],
        fetched_after=datetime.now(timezone.utc),
        limit=10,
    )

    sql, params = cursor.execute.call_args.args
    assert "COUNT(*)" not in sql
    assert "OFFSET" not in sql
    assert "LIMIT %s" in sql
    assert params[-1] == 11
    assert result["has_more"] is False


def test_cursor_pagination_is_stable_and_has_no_duplicates() -> None:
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
            _create_temp_search_tables(cur)
            _seed_attribution_scenarios(cur)

            first, _ = _search(cur, ["only"], limit=3)
            second, _ = _search(
                cur,
                ["only"],
                limit=3,
                cursor_ingested_at=first["next_ingested_at"],
                cursor_article_id=first["next_article_id"],
            )

    first_ids = [item["article_id"] for item in first["items"]]
    second_ids = [item["article_id"] for item in second["items"]]
    assert first["has_more"] is True
    assert len(first_ids) == 3
    assert len(second_ids) == 3
    assert set(first_ids).isdisjoint(second_ids)


def test_service_cursor_round_trip_preserves_window_and_search(monkeypatch) -> None:
    adapter = _FakeAdapter()
    ingested_at = datetime(2026, 8, 12, 8, 30, tzinfo=timezone.utc)
    adapter.news_summaries.search_with_attribution = Mock(
        side_effect=[
            {
                "items": [],
                "has_more": True,
                "next_ingested_at": ingested_at,
                "next_article_id": "article-10",
            },
            {
                "items": [],
                "has_more": False,
                "next_ingested_at": None,
                "next_article_id": None,
            },
        ]
    )
    monkeypatch.setattr(articles_service, "_get_adapter_safe", lambda: adapter)

    first = articles_service.search_articles(query="raw", lookback_days=45)
    second = articles_service.search_articles(
        query="raw",
        lookback_days=45,
        cursor=first["next_cursor"],
    )

    second_kwargs = adapter.news_summaries.search_with_attribution.call_args_list[1].kwargs
    assert first["has_more"] is True
    assert second["window_start"] == first["window_start"]
    assert second_kwargs["cursor_ingested_at"] == ingested_at
    assert second_kwargs["cursor_article_id"] == "article-10"
    assert second_kwargs["terms"] == ["raw"]

    with pytest.raises(ValueError, match="does not match"):
        articles_service.search_articles(
            query="different",
            lookback_days=45,
            cursor=first["next_cursor"],
        )


def test_service_cursor_digest_ignores_whitespace_variants(monkeypatch) -> None:
    adapter = _FakeAdapter()
    ingested_at = datetime(2026, 8, 12, 8, 30, tzinfo=timezone.utc)
    adapter.news_summaries.search_with_attribution = Mock(
        side_effect=[
            {
                "items": [],
                "has_more": True,
                "next_ingested_at": ingested_at,
                "next_article_id": "article-10",
            },
            {
                "items": [],
                "has_more": False,
                "next_ingested_at": None,
                "next_article_id": None,
            },
        ]
    )
    monkeypatch.setattr(articles_service, "_get_adapter_safe", lambda: adapter)

    # 「双减  课后」（双空格）与「双减 课后」（单空格）规范化后是同一组词
    first = articles_service.search_articles(query="双减　课后", lookback_days=45)
    second = articles_service.search_articles(
        query="双减  课后",
        lookback_days=45,
        cursor=first["next_cursor"],
    )
    assert second["window_start"] == first["window_start"]

    # 换成不同的词集则拒绝旧游标
    with pytest.raises(ValueError, match="does not match"):
        articles_service.search_articles(
            query="双减 作业",
            lookback_days=45,
            cursor=first["next_cursor"],
        )


def test_multi_term_search_requires_all_terms_in_same_article() -> None:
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
            _create_temp_search_tables(cur)
            _seed_attribution_scenarios(cur)

            # 原文同时含两个词 → 命中主稿
            both, _ = _search(cur, ["sharedterm", "primary"])
            assert [item["article_id"] for item in both["items"]] == ["attr-dup-primary"]
            assert both["items"][0]["attribution_matched_article_title"] is None

            # 原文只含其中一个词 → 不命中
            either, _ = _search(cur, ["sharedterm", "keywordonly"])
            assert either["items"] == []

            # 重复稿含词1、主稿含词2：两条物理文章各自都不满足 AND，
            # 归并到主稿后也不得当作命中返回
            split, _ = _search(cur, ["duplicateonly", "primary"])
            assert split["items"] == []


def test_multi_term_summary_only_hit_returns_article_once() -> None:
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
            _create_temp_search_tables(cur)
            _seed_attribution_scenarios(cur)

            # 两个词都只在 llm_summary 里：raw_hits 不命中，摘要路径补充命中；
            # match_rank=1 的行经 DISTINCT ON 归并后该文章只出现一次，
            # 归并到自身因此不携带 matched_article_title。
            summary_only, _ = _search(cur, ["summaryalpha", "补充词"])
            assert [
                item["article_id"] for item in summary_only["items"]
            ] == ["attr-summary-multi"]
            assert (
                summary_only["items"][0]["attribution_matched_article_title"] is None
            )

            # 摘要路径的 AND 语义（表达式条件）：第二个词全库不存在时，
            # 不得只凭第一个词（summaryalpha 在 llm_summary 里）放行
            partial, _ = _search(cur, ["summaryalpha", "nowhere-term"])
            assert partial["items"] == []

            # 反序同样必须为空：全库不存在的词在前、摘要里才有的词在后。
            # 若 llm_any_condition 的外层括号被去掉，AND 优先级高于 OR，
            # 最后一个词会脱离其余全部条件单独成枝，summaryalpha 将凭一己之力放行
            reversed_order, _ = _search(cur, ["nowhere-term", "summaryalpha"])
            assert reversed_order["items"] == []


def test_summary_path_hits_when_a_term_lives_only_in_summary() -> None:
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
            _create_temp_search_tables(cur)
            _seed_attribution_scenarios(cur)

            # 摘要路径的本意是「摘要对命中有贡献」：一个词在原文、
            # 另一个词仅在摘要时，原文路径不满足，但摘要路径
            # （表达式全部命中 + 至少一个词在 llm_summary）应当命中
            cross, _ = _search(cur, ["rawlacksboth", "补充词"])
            assert [item["article_id"] for item in cross["items"]] == [
                "attr-summary-multi"
            ]
            assert cross["items"][0]["attribution_matched_article_title"] is None

            # 同理：一个词在标题、另一个词仅在摘要 → 命中
            title_cross, _ = _search(cur, ["multi", "补充词"])
            assert [item["article_id"] for item in title_cross["items"]] == [
                "attr-summary-multi"
            ]


def test_summary_path_requires_a_term_in_llm_summary() -> None:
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
            _create_temp_search_tables(cur)
            _seed_attribution_scenarios(cur)

            # 所有词都在 ns 标题/正文里、但没有任何词在 llm_summary 里，
            # 且原文不含这些词（ns 与原文不一致的构造）：
            # 「摘要对命中有贡献」不成立 → 摘要路径不得命中
            no_summary_contribution, _ = _search(cur, ["NswordA", "NswordB"])
            assert no_summary_contribution["items"] == []


def test_full_db_search_matches_like_wildcards_literally_with_real_sql() -> None:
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
            _create_temp_search_tables(cur)
            _seed_attribution_scenarios(cur)

            # a_c 按字面匹配，不把 _ 当「任意单字符」命中 abc
            assert [
                item["article_id"] for item in _search(cur, ["a_c"])[0]["items"]
            ] == ["attr-lit-underscore"]
            assert [
                item["article_id"] for item in _search(cur, ["abc"])[0]["items"]
            ] == ["attr-lit-abc"]

            # 100% 按字面匹配，不命中 1000
            assert [
                item["article_id"] for item in _search(cur, ["100%"])[0]["items"]
            ] == ["attr-lit-percent"]
            assert [
                item["article_id"] for item in _search(cur, ["1000"])[0]["items"]
            ] == ["attr-lit-thousand"]

            # 转义在多词下同样生效
            assert [
                item["article_id"]
                for item in _search(cur, ["a_c", "下划线"])[0]["items"]
            ] == ["attr-lit-underscore"]


def test_full_db_search_matches_backslash_literally_with_real_sql() -> None:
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
            _create_temp_search_tables(cur)
            _seed_attribution_scenarios(cur)

            # 反斜杠是 LIKE 的默认转义符：检索 a\b 只命中字面含 a\b 的文本，
            # 不得因转义符被吞而退化成 %ab% 之类命中 abc
            assert [
                item["article_id"] for item in _search(cur, ["a\\b"])[0]["items"]
            ] == ["attr-lit-backslash"]


def test_multi_term_cursor_pagination_is_stable_and_has_no_duplicates() -> None:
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
            _create_temp_search_tables(cur)
            _seed_attribution_scenarios(cur)

            first, _ = _search(cur, ["only", "body"], limit=3)
            second, _ = _search(
                cur,
                ["only", "body"],
                limit=3,
                cursor_ingested_at=first["next_ingested_at"],
                cursor_article_id=first["next_article_id"],
            )

    first_ids = [item["article_id"] for item in first["items"]]
    second_ids = [item["article_id"] for item in second["items"]]
    assert first["has_more"] is True
    assert len(first_ids) == 3
    assert len(second_ids) == 3
    assert set(first_ids).isdisjoint(second_ids)


@contextmanager
def _seeded_search_cursor() -> Iterator[psycopg.Cursor]:
    """真实 Postgres 临时表 + 归因种子数据。"""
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
            _create_temp_search_tables(cur)
            _seed_attribution_scenarios(cur)
            yield cur


def _search_article_ids(cur: psycopg.Cursor, terms: list[str]) -> list[str]:
    result, _ = _search(cur, terms)
    return [item["article_id"] for item in result["items"]]


def test_search_matches_article_when_only_fetch_source_contains_term() -> None:
    with _seeded_search_cursor() as cur:
        assert _search_article_ids(cur, ["qianlongsrc"]) == ["attr-src-raw"]
        # 摘要侧 source 是另一个值：命中只可能来自 raw_articles.source
        cur.execute(
            "SELECT source FROM news_summaries WHERE article_id = 'attr-src-raw'"
        )
        assert cur.fetchone()["source"] == "othersrc"


def test_search_matches_title_term_and_fetch_source_term_together() -> None:
    with _seeded_search_cursor() as cur:
        # 本次 bug 的最小复现：标题含「全球妇女峰会」、source 含 qianlongcombo，
        # 正文两个词都没有，逐词 AND 也必须命中
        assert _search_article_ids(cur, ["全球妇女峰会"]) == ["attr-src-combo"]
        assert _search_article_ids(cur, ["qianlongcombo"]) == ["attr-src-combo"]
        assert _search_article_ids(cur, ["全球妇女峰会", "qianlongcombo"]) == [
            "attr-src-combo"
        ]


def test_search_matches_source_term_on_raw_only_article() -> None:
    with _seeded_search_cursor() as cur:
        cur.execute(
            "SELECT count(*) AS total FROM news_summaries "
            "WHERE article_id = 'attr-src-rawonly'"
        )
        assert cur.fetchone()["total"] == 0
        assert _search_article_ids(cur, ["qianlongrawonly"]) == ["attr-src-rawonly"]


def test_summary_path_matches_news_summaries_source_term() -> None:
    with _seeded_search_cursor() as cur:
        # 两个词分别只在 llm_summary 与 news_summaries.source 里；
        # 原文侧（标题/正文/source）都不含，命中只可能来自摘要路径
        cur.execute(
            "SELECT title || ' ' || coalesce(content_markdown, '') || ' ' "
            "|| coalesce(source, '') AS raw_text "
            "FROM raw_articles WHERE article_id = 'attr-src-summary'"
        )
        assert "summarysrc" not in cur.fetchone()["raw_text"]
        assert _search_article_ids(cur, ["summarysrcword", "summarysrcsource"]) == [
            "attr-src-summary"
        ]


def test_source_terms_still_require_all_terms_on_the_same_row() -> None:
    with _seeded_search_cursor() as cur:
        # 两篇文章各只含一个词：词 A 在标题、词 B 在另一篇的 source，
        # 任何 OR 化（把 source 条件摘出 AND 组）都会让它们被放行
        assert _search_article_ids(cur, ["andalpha"]) == ["attr-and-first"]
        assert _search_article_ids(cur, ["andbeta"]) == ["attr-and-second"]
        assert _search_article_ids(cur, ["andalpha", "andbeta"]) == []


def _normalize_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _source_index_migration_text() -> str:
    migrations_dir = Path(__file__).parents[1] / "database" / "migrations"
    paths = sorted(migrations_dir.glob("*_add_source_to_search_expressions.sql"))
    assert len(paths) == 1, f"expected exactly one source index migration, got {paths}"
    return paths[0].read_text(encoding="utf-8")


def _create_index_statement(text: str, index_name: str) -> str:
    marker = f"create index if not exists {index_name}"
    assert marker in text, marker
    start = text.index(marker)
    end = text.index(");", start) + 2
    return text[start:end]


def test_source_search_index_migration_matches_search_expressions() -> None:
    migration_text = _source_index_migration_text()
    up_text, down_text = migration_text.split("-- migrate:down", 1)
    normalized_up = _normalize_whitespace(up_text)
    # 索引复用原名，不再引入 *_src_trgm
    assert "_src_trgm" not in _normalize_whitespace(migration_text)

    for index_name, expression in (
        ("raw_articles_search_expr_trgm", RAW_SEARCH_TEXT_EXPRESSION),
        ("news_summaries_search_expr_trgm", SUMMARY_SEARCH_TEXT_EXPRESSION),
    ):
        # 只断言 up 段：同名 drop + 同名 create，新表达式必须落在对应
        # create index 语句里（down 段的旧表达式不得蒙混过关）
        assert f"drop index if exists public.{index_name}" in normalized_up
        create_statement = _create_index_statement(normalized_up, index_name)
        without_alias = _normalize_whitespace(
            expression.replace("ra.", "").replace("ns.", "")
        )
        assert without_alias in create_statement, index_name

    # down 段：同名索引重建回不含 source 的旧表达式
    normalized_down = _normalize_whitespace(down_text)
    for index_name in (
        "raw_articles_search_expr_trgm",
        "news_summaries_search_expr_trgm",
    ):
        assert f"drop index if exists public.{index_name}" in normalized_down
        down_statement = _create_index_statement(normalized_down, index_name)
        assert "coalesce(source, '')" not in down_statement, index_name


def _console_user() -> ConsoleUser:
    return ConsoleUser(
        method="test",
        user_id="admin-id",
        username="admin",
        display_name="管理员",
        role="admin",
    )


def test_article_search_route_returns_normalized_terms(monkeypatch) -> None:
    adapter = _FakeAdapter()
    monkeypatch.setattr(articles_service, "_get_adapter_safe", lambda: adapter)
    app = create_app()
    app.dependency_overrides[require_console_user] = _console_user
    client = TestClient(app)

    response = client.get("/api/articles/search", params={"q": "双减　课后 双减"})

    assert response.status_code == 200
    assert response.json()["terms"] == ["双减", "课后"]


def test_article_search_route_rejects_more_than_ten_terms(monkeypatch) -> None:
    def fail_get_adapter():
        raise AssertionError("over-limit searches must not reach the database adapter")

    monkeypatch.setattr(articles_service, "_get_adapter_safe", fail_get_adapter)
    app = create_app()
    app.dependency_overrides[require_console_user] = _console_user
    client = TestClient(app)

    response = client.get(
        "/api/articles/search",
        params={"q": " ".join(f"词{i}" for i in range(11))},
    )

    assert response.status_code == 422
    assert "检索词最多" in response.json()["detail"]
