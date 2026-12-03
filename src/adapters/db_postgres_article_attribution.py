from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional, Sequence

import psycopg

from src.adapters.sql_search import ilike_all_clauses, ilike_any_clause


RAW_SEARCH_TEXT_EXPRESSION = (
    "(coalesce(ra.title, '') || ' ' || coalesce(ra.content_markdown, '') || ' ' || "
    "coalesce(ra.source, ''))"
)
SUMMARY_SEARCH_TEXT_EXPRESSION = (
    "(coalesce(ns.title, '') || ' ' || coalesce(ns.llm_summary, '') || ' ' || "
    "coalesce(ns.content_markdown, '') || ' ' || coalesce(ns.source, ''))"
)


def search_article_attributions(
    cur: psycopg.Cursor,
    *,
    terms: Sequence[str],
    fetched_after: datetime,
    limit: int,
    cursor_ingested_at: Optional[datetime] = None,
    cursor_article_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Search the full article pipeline and resolve each hit to its primary article.

    terms 是切词、去重后的词列表，词与词之间 AND，且每个词的所有命中都必须
    落在同一篇物理文章上（条件全部作用于同一行）。
    """
    safe_limit = max(1, min(int(limit or 20), 100))
    if not terms:
        raise ValueError("Article search terms must not be empty")
    if (cursor_ingested_at is None) != (cursor_article_id is None):
        raise ValueError("Article search cursor fields must be provided together")
    # summary_hits 的两组条件各管一件事：表达式条件保证「每个词都命中」（表达式
    # 必须与 trigram GIN 索引定义逐字一致，否则索引静默失效），llm_summary 的 OR
    # 组保证「摘要对命中有贡献」（至少一个词落在 LLM 摘要里）。摘要路径的本意是
    # 补充「靠摘要才命中」的文章，而不是要求所有词都出现在摘要里——那会漏掉一个
    # 词在原文、另一个词仅在摘要的跨字段命中。
    raw_term_clauses, like_patterns = ilike_all_clauses(
        RAW_SEARCH_TEXT_EXPRESSION, terms
    )
    summary_term_clauses, _ = ilike_all_clauses(SUMMARY_SEARCH_TEXT_EXPRESSION, terms)
    raw_term_conditions = " AND ".join(raw_term_clauses)
    summary_term_conditions = " AND ".join(summary_term_clauses)
    # llm_summary 可能为 NULL，ILIKE 前先 COALESCE 成空串
    llm_summary_expression = "COALESCE(ns.llm_summary, '')"
    llm_any_condition, _ = ilike_any_clause(llm_summary_expression, terms)
    cursor_clause = ""
    cursor_params: tuple[Any, ...] = ()
    if cursor_ingested_at is not None and cursor_article_id is not None:
        cursor_clause = """
            WHERE (
                ingested_at < %s
                OR (ingested_at = %s AND canonical_article_id > %s)
            )
        """
        cursor_params = (cursor_ingested_at, cursor_ingested_at, cursor_article_id)
    sql = f"""
        WITH raw_hits AS (
            SELECT
                ra.article_id,
                ra.title AS matched_title,
                ra.fetched_at AS matched_fetched_at,
                0 AS match_rank
            FROM raw_articles ra
            WHERE ra.fetched_at >= %s
              AND {raw_term_conditions}
        ),
        -- Assumption: raw_articles is never pruned, so every news_summaries ID remains joinable.
        summary_hits AS (
            SELECT
                ns.article_id,
                COALESCE(ra.title, ns.title) AS matched_title,
                ra.fetched_at AS matched_fetched_at,
                1 AS match_rank
            FROM news_summaries ns
            JOIN raw_articles ra ON ra.article_id = ns.article_id
            WHERE ra.fetched_at >= %s
              AND {summary_term_conditions}
              AND {llm_any_condition}
        ),
        matched_hits AS (
            SELECT * FROM raw_hits
            UNION ALL
            SELECT * FROM summary_hits
        ),
        resolved_hits AS (
            SELECT
                CASE
                    WHEN fa.status = 'duplicate'
                         AND NULLIF(fa.primary_article_id, '') IS NOT NULL
                    THEN fa.primary_article_id
                    ELSE h.article_id
                END AS canonical_article_id,
                h.article_id AS matched_article_id,
                h.matched_title,
                h.matched_fetched_at,
                h.match_rank
            FROM matched_hits h
            LEFT JOIN filtered_articles fa ON fa.article_id = h.article_id
        ),
        canonical_hits AS (
            SELECT DISTINCT ON (canonical_article_id)
                canonical_article_id,
                matched_article_id,
                matched_title
            FROM resolved_hits
            ORDER BY
                canonical_article_id,
                (matched_article_id = canonical_article_id) DESC,
                match_rank,
                matched_fetched_at DESC NULLS LAST,
                matched_article_id
        ),
        ranked_hits AS (
            SELECT
                ch.*,
                COALESCE(ns.created_at, ra.fetched_at) AS ingested_at
            FROM canonical_hits ch
            LEFT JOIN raw_articles ra ON ra.article_id = ch.canonical_article_id
            LEFT JOIN news_summaries ns ON ns.article_id = ch.canonical_article_id
        ),
        page_hits AS (
            SELECT *
            FROM ranked_hits
            {cursor_clause}
            ORDER BY ingested_at DESC NULLS LAST, canonical_article_id
            -- Fetch one sentinel row so callers can expose has_more without an exact total.
            LIMIT %s
        ),
        -- 人工复核只看「首次操作」：每个决定行（管理员各自一行 / 值班按班次一行）
        -- 从待处理第一次变成采纳/备选/放弃时的那次决定，之后的改动一律不看。
        -- 决定表只存当前状态，首次操作从 review_events 审计日志里还原：
        --   值班：shift_review.decide（批量，before/after 按下标对齐，before 可为
        --         null = 当时还没有行）与 shift_review.update（单条）；
        --   管理员：manual_review.decide 与 duty_summary.import（值班结果导入），
        --         before/after 按 article_id 对齐，owner = 操作人。
        -- 决定必然晚于文章入库，事件扫描下限取本页文章最早的入库时间。
        event_window AS (
            SELECT COALESCE(MIN(ingested_at), 'infinity'::timestamptz) AS since
            FROM page_hits
        ),
        review_transitions AS (
            SELECT
                'duty'::text AS workspace,
                e.target_id AS scope_id,
                a.value ->> 'article_id' AS article_id,
                e.before_data -> 'items' -> (a.ord::int - 1) ->> 'decision'
                    AS before_decision,
                a.value ->> 'decision' AS after_decision,
                e.actor_user_id,
                e.created_at,
                e.id AS event_id
            FROM review_events e
            CROSS JOIN event_window w
            CROSS JOIN LATERAL JSONB_ARRAY_ELEMENTS(
                CASE WHEN JSONB_TYPEOF(e.after_data -> 'items') = 'array'
                     THEN e.after_data -> 'items' ELSE '[]'::jsonb END
            ) WITH ORDINALITY AS a(value, ord)
            WHERE e.target_type = 'shift_review_batch'
              AND e.action = 'shift_review.decide'
              AND e.created_at >= w.since

            UNION ALL

            SELECT
                'duty'::text,
                e.after_data ->> 'shift_id',
                e.after_data ->> 'article_id',
                e.before_data ->> 'decision',
                e.after_data ->> 'decision',
                e.actor_user_id,
                e.created_at,
                e.id
            FROM review_events e
            CROSS JOIN event_window w
            WHERE e.target_type = 'shift_review'
              AND e.action = 'shift_review.update'
              AND e.created_at >= w.since

            UNION ALL

            SELECT
                'admin'::text,
                e.actor_user_id::text,
                a.value ->> 'article_id',
                (
                    SELECT b.value ->> 'status'
                    FROM JSONB_ARRAY_ELEMENTS(
                        CASE WHEN JSONB_TYPEOF(e.before_data -> a.list_key) = 'array'
                             THEN e.before_data -> a.list_key ELSE '[]'::jsonb END
                    ) AS b(value)
                    WHERE b.value ->> 'article_id' = a.value ->> 'article_id'
                    LIMIT 1
                ),
                a.value ->> 'status',
                e.actor_user_id,
                e.created_at,
                e.id
            FROM review_events e
            CROSS JOIN event_window w
            CROSS JOIN LATERAL (
                SELECT
                    CASE WHEN e.action = 'duty_summary.import'
                         THEN 'manual_reviews' ELSE 'items' END AS list_key
            ) k
            CROSS JOIN LATERAL (
                SELECT x.value, k.list_key
                FROM JSONB_ARRAY_ELEMENTS(
                    CASE WHEN JSONB_TYPEOF(e.after_data -> k.list_key) = 'array'
                         THEN e.after_data -> k.list_key ELSE '[]'::jsonb END
                ) AS x(value)
            ) a
            WHERE (
                    (e.target_type = 'manual_review_batch'
                     AND e.action = 'manual_review.decide')
                 OR (e.target_type = 'duty_shift'
                     AND e.action = 'duty_summary.import')
              )
              AND e.created_at >= w.since
        ),
        first_decisions AS (
            SELECT DISTINCT ON (t.workspace, t.scope_id, t.article_id)
                t.workspace,
                t.scope_id,
                t.article_id,
                t.after_decision AS decision,
                t.actor_user_id,
                t.created_at AS decided_at
            FROM review_transitions t
            JOIN page_hits ph ON ph.canonical_article_id = t.article_id
            WHERE COALESCE(t.before_decision, 'pending') = 'pending'
              AND t.after_decision IN ('selected', 'backup', 'discarded', 'exported')
            ORDER BY t.workspace, t.scope_id, t.article_id, t.created_at, t.event_id
        ),
        -- 审计里找不到首次操作的行（值班/管理员的批量放弃只记条数，不记逐条；
        -- 或审计日志之前的老数据）退回当前状态：批量放弃只作用于待处理，
        -- 所以这类行的当前状态通常就是它的首次操作。
        decision_rows AS (
            SELECT
                mr.article_id,
                'admin'::text AS workspace,
                CASE WHEN fd.article_id IS NOT NULL
                     THEN COALESCE(fu.display_name, mr.decided_by)
                     ELSE COALESCE(u.display_name, mr.decided_by)
                END AS actor,
                COALESCE(fd.decided_at, mr.decided_at) AS decided_at,
                COALESCE(fd.decision, mr.status) AS decision,
                mr.status AS current_decision
            FROM manual_reviews mr
            JOIN page_hits ph ON ph.canonical_article_id = mr.article_id
            LEFT JOIN console_users u ON u.id = mr.decided_by_user_id
            LEFT JOIN first_decisions fd
              ON fd.workspace = 'admin'
             AND fd.scope_id = mr.owner_user_id::text
             AND fd.article_id = mr.article_id
            LEFT JOIN console_users fu ON fu.id = fd.actor_user_id

            UNION ALL

            SELECT
                sr.article_id,
                'duty'::text AS workspace,
                CASE WHEN fd.article_id IS NOT NULL
                     THEN fu.display_name
                     ELSE u.display_name
                END AS actor,
                COALESCE(fd.decided_at, sr.decided_at) AS decided_at,
                COALESCE(fd.decision, sr.decision) AS decision,
                sr.decision AS current_decision
            FROM shift_reviews sr
            JOIN page_hits ph ON ph.canonical_article_id = sr.article_id
            LEFT JOIN console_users u ON u.id = sr.updated_by_user_id
            LEFT JOIN first_decisions fd
              ON fd.workspace = 'duty'
             AND fd.scope_id = sr.shift_id::text
             AND fd.article_id = sr.article_id
            LEFT JOIN console_users fu ON fu.id = fd.actor_user_id
        ),
        decisions AS (
            SELECT
                article_id,
                -- 「放弃」只认首次就放弃、且没有任何一方首次采纳/备选过的文章。
                BOOL_OR(decision = 'discarded')
                    AND NOT BOOL_OR(decision IN ('selected', 'backup', 'exported'))
                    AS has_discarded,
                JSONB_AGG(
                    JSONB_BUILD_OBJECT(
                        'workspace', workspace,
                        'actor', actor,
                        'decided_at', decided_at,
                        'decision', decision,
                        'current_decision', current_decision
                    )
                    ORDER BY decided_at DESC NULLS LAST, workspace
                ) AS manual_decisions
            FROM decision_rows
            GROUP BY article_id
        ),
        -- 「有存档」口径：只有 matched；
        -- pending 仍待人工确认，processing/unmatched/rejected 都不算。
        archive_links AS (
            SELECT
                sri.article_id,
                JSONB_AGG(
                    JSONB_BUILD_OBJECT(
                        'item_id', sri.id,
                        'report_type', sr.report_type,
                        'report_date', sr.report_date,
                        'link_status', sri.link_status,
                        'title', sri.title,
                        'body', sri.body,
                        'source', sri.source
                    )
                    ORDER BY sr.report_date DESC, sri.id
                ) AS links
            FROM submitted_report_items sri
            JOIN submitted_reports sr ON sr.id = sri.report_id
            JOIN page_hits ph ON ph.canonical_article_id = sri.article_id
            WHERE sri.link_status = 'matched'
            GROUP BY sri.article_id
        ),
        enriched AS (
            SELECT
                ph.canonical_article_id AS article_id,
                COALESCE(ns.title, pa.title, ra.title) AS title,
                COALESCE(ns.source, pa.source, ra.source) AS source,
                COALESCE(ns.publish_time, pa.publish_time, ra.publish_time) AS publish_time,
                COALESCE(ns.publish_time_iso, pa.publish_time_iso, ra.publish_time_iso)
                    AS publish_time_iso,
                COALESCE(ns.url, pa.url, ra.url) AS url,
                ns.llm_summary,
                COALESCE(fa.keywords, pa.keywords, ns.llm_keywords, '{{}}'::text[]) AS keywords,
                COALESCE(ns.llm_keywords, '{{}}'::text[]) AS llm_keywords,
                COALESCE(ns.score, pa.score) AS score,
                COALESCE(ns.raw_relevance_score, pa.raw_relevance_score)
                    AS raw_relevance_score,
                COALESCE(ns.keyword_bonus_score, pa.keyword_bonus_score)
                    AS keyword_bonus_score,
                ns.sentiment_label,
                ns.sentiment_confidence,
                ns.status,
                ns.summary_status,
                ns.external_importance_status,
                ns.external_importance_score,
                ns.is_beijing_related,
                ns.is_beijing_related_llm,
                ns.external_importance_checked_at,
                ns.summary_generated_at,
                ns.created_at,
                ns.updated_at,
                CASE
                    WHEN COALESCE(d.has_discarded, FALSE) THEN 'discarded'
                    WHEN (
                        (
                            ns.article_id IS NOT NULL
                            AND ns.status IS DISTINCT FROM 'external_filtered'
                         )
                        OR (
                            ns.article_id IS NULL
                            AND fa.article_id IS NOT NULL
                            AND pa.status IS DISTINCT FROM 'filtered_out'
                        )
                    )
                    THEN 'not_reviewed'
                    WHEN ns.status = 'external_filtered'
                    THEN 'importance_below'
                    WHEN pa.status = 'filtered_out'
                    THEN 'relevance_below'
                    WHEN fa.article_id IS NULL
                    THEN 'keyword_missed'
                    ELSE 'not_reviewed'
                END AS attribution_level,
                COALESCE(ns.created_at, ra.fetched_at) AS attribution_ingested_at,
                CASE
                    WHEN ns.created_at IS NOT NULL THEN 'news_summaries.created_at'
                    ELSE 'raw_articles.fetched_at'
                END AS attribution_ingested_at_source,
                COALESCE(ns.score, pa.score) AS attribution_relevance_score,
                ns.external_importance_score AS attribution_importance_score,
                COALESCE(d.manual_decisions, '[]'::jsonb) AS attribution_manual_decisions,
                CASE
                    WHEN ph.matched_article_id <> ph.canonical_article_id
                    THEN ph.matched_title
                    ELSE NULL
                END AS attribution_matched_article_title,
                COALESCE(al.links, '[]'::jsonb) AS archive_links,
                sf.feedback_type AS score_feedback_type,
                sf.notes AS score_feedback_notes
            FROM page_hits ph
            LEFT JOIN raw_articles ra ON ra.article_id = ph.canonical_article_id
            LEFT JOIN filtered_articles fa ON fa.article_id = ph.canonical_article_id
            LEFT JOIN primary_articles pa ON pa.article_id = ph.canonical_article_id
            LEFT JOIN news_summaries ns ON ns.article_id = ph.canonical_article_id
            LEFT JOIN decisions d ON d.article_id = ph.canonical_article_id
            LEFT JOIN archive_links al ON al.article_id = ph.canonical_article_id
            -- 与人工筛选列表同一口径：反馈绑定当前评分上下文（prompt_key + prompt_version）
            LEFT JOIN score_feedbacks sf
              ON sf.article_id = ns.article_id
             AND sf.prompt_key = ns.external_importance_raw ->> 'prompt_key'
             AND sf.prompt_version = ns.external_importance_raw ->> 'prompt_version'
        )
        SELECT enriched.*
        FROM enriched
        ORDER BY attribution_ingested_at DESC NULLS LAST, article_id
    """
    cur.execute(
        sql,
        (
            fetched_after,
            *like_patterns,
            fetched_after,
            *like_patterns,
            *like_patterns,
            *cursor_params,
            safe_limit + 1,
        ),
    )
    rows = [dict(row) for row in cur.fetchall()]
    has_more = len(rows) > safe_limit
    items = rows[:safe_limit]
    last_item = items[-1] if items else None
    return {
        "items": items,
        "limit": safe_limit,
        "has_more": has_more,
        "next_ingested_at": (
            last_item.get("attribution_ingested_at") if has_more and last_item else None
        ),
        "next_article_id": last_item.get("article_id") if has_more and last_item else None,
    }


__all__ = [
    "RAW_SEARCH_TEXT_EXPRESSION",
    "SUMMARY_SEARCH_TEXT_EXPRESSION",
    "search_article_attributions",
]
