from __future__ import annotations

from concurrent.futures import as_completed
from typing import Any, Dict, List, Optional, Tuple

from src.adapters.db_postgres_core import get_adapter
from src.adapters.llm_scoring import score_text
from src.business_config import get_business_config
from src.config import get_settings
from src.domain import PrimaryArticleForScoring
from src.workers import (
    ContextPropagatingThreadPoolExecutor,
    log_error,
    log_info,
    fetch_size_with_seen,
    log_summary,
    take_unseen,
    worker_session,
)

WORKER = "score"

ScoreSuccess = Tuple[PrimaryArticleForScoring, Optional[int], int, Optional[int], Dict[str, Any]]
ScoreCandidate = Tuple[PrimaryArticleForScoring, int, List[Dict[str, Any]]]
KEYWORD_SKIP_REASON = "keyword_bonus_below_threshold"
KEYWORD_EXCLUDED_REASON = "keyword_excluded"


def _score_item(item: PrimaryArticleForScoring) -> Optional[int]:
    text = item.content or ""
    if not text.strip():
        return None
    return score_text(text)


def _collect_text_sources(item: PrimaryArticleForScoring) -> List[str]:
    sources: List[str] = []
    if item.title:
        sources.append(str(item.title))
    if item.content:
        sources.append(str(item.content))
    for keyword in item.keywords or []:
        if keyword:
            sources.append(str(keyword))
    return sources


def _match_excluded_keywords(
    item: PrimaryArticleForScoring, rules: List[str]
) -> List[Dict[str, Any]]:
    """Return the exclusion rules hit by title, content or recorded keywords.

    Matching semantics are identical to ``_calculate_keyword_bonus``: plain
    case-sensitive substring against the same three text sources.
    """

    if not rules:
        return []
    haystacks = _collect_text_sources(item)
    excluded_rules: List[Dict[str, Any]] = []
    for keyword in rules:
        if not keyword:
            continue
        if any(keyword in text for text in haystacks):
            excluded_rules.append(
                {
                    "rule_id": f"exclude:{keyword}",
                    "label": keyword,
                }
            )
    return excluded_rules


def _calculate_keyword_bonus(
    item: PrimaryArticleForScoring, rules: Dict[str, int]
) -> Tuple[int, List[Dict[str, Any]]]:
    if not rules:
        return 0, []
    haystacks = _collect_text_sources(item)
    matched_rules: List[Dict[str, Any]] = []
    total_bonus = 0
    for keyword, bonus in rules.items():
        if not keyword:
            continue
        if any(keyword in text for text in haystacks):
            matched_rules.append(
                {
                    "rule_id": f"keyword:{keyword}",
                    "label": keyword,
                    "bonus": int(bonus),
                }
            )
            total_bonus += int(bonus)
    return total_bonus, matched_rules


def _compose_score_details(
    raw_score: Optional[int],
    bonus: int,
    final_score: Optional[int],
    matched_rules: List[Dict[str, Any]],
) -> Dict[str, Any]:
    return {
        "raw_relevance_score": raw_score,
        "keyword_bonus_score": bonus,
        "final_score": final_score,
        "matched_rules": matched_rules,
    }


def _partition_scoring_rows(
    rows: List[PrimaryArticleForScoring],
    bonus_rules: Dict[str, int],
    exclusion_keywords: List[str],
    threshold: int,
) -> Tuple[List[ScoreSuccess], List[ScoreCandidate], List[str], int]:
    skipped: List[ScoreSuccess] = []
    candidates: List[ScoreCandidate] = []
    failures: List[str] = []
    excluded_count = 0
    for item in rows:
        try:
            # 排除名单先于加分计算：命中即淘汰，连加分都不算
            excluded_rules = _match_excluded_keywords(item, exclusion_keywords)
            if excluded_rules:
                score_details = _compose_score_details(None, 0, None, [])
                score_details.update(
                    {
                        "excluded_rules": excluded_rules,
                        "llm_skipped": True,
                        "skip_reason": KEYWORD_EXCLUDED_REASON,
                    }
                )
                skipped.append((item, None, 0, None, score_details))
                excluded_count += 1
                continue
            bonus_score, matched_rules = _calculate_keyword_bonus(item, bonus_rules)
        except Exception as exc:
            failures.append(item.article_id)
            log_error(WORKER, item.article_id, exc)
            continue
        if bonus_rules and 100 + bonus_score < threshold:
            score_details = _compose_score_details(
                None,
                bonus_score,
                bonus_score,
                matched_rules,
            )
            score_details.update(
                {
                    "llm_skipped": True,
                    "skip_reason": KEYWORD_SKIP_REASON,
                }
            )
            skipped.append(
                (
                    item,
                    None,
                    bonus_score,
                    bonus_score,
                    score_details,
                )
            )
            continue
        candidates.append((item, bonus_score, matched_rules))
    return skipped, candidates, failures, excluded_count


def _process_scores_single_worker(
    rows: List[PrimaryArticleForScoring],
    bonus_rules: Dict[str, int],
    exclusion_keywords: List[str],
    threshold: int,
) -> Tuple[List[ScoreSuccess], List[str], int, int]:
    successes, candidates, failures, excluded_count = _partition_scoring_rows(
        rows,
        bonus_rules,
        exclusion_keywords,
        threshold,
    )
    bonus_skipped_count = len(successes) - excluded_count

    for row, bonus_score, matched_rules in candidates:
        try:
            raw_score = _score_item(row)
            final_score: Optional[int] = None
            if raw_score is not None:
                final_score = raw_score + bonus_score
            score_details = _compose_score_details(raw_score, bonus_score, final_score, matched_rules)
            successes.append((row, raw_score, bonus_score, final_score, score_details))
            rules_info = ",".join(rule["rule_id"] for rule in matched_rules) if matched_rules else "-"
            log_info(
                WORKER,
                f"OK {row.article_id}: raw={raw_score} bonus={bonus_score} final={final_score} rules={rules_info}",
            )
        except Exception as exc:
            failures.append(row.article_id)
            log_error(WORKER, row.article_id, exc)

    return successes, failures, excluded_count, bonus_skipped_count


def _process_scores_multi_worker(
    rows: List[PrimaryArticleForScoring],
    workers: int,
    bonus_rules: Dict[str, int],
    exclusion_keywords: List[str],
    threshold: int,
) -> Tuple[List[ScoreSuccess], List[str], int, int]:
    successes, candidates, failures, excluded_count = _partition_scoring_rows(
        rows,
        bonus_rules,
        exclusion_keywords,
        threshold,
    )
    bonus_skipped_count = len(successes) - excluded_count

    if not candidates:
        return successes, failures, excluded_count, bonus_skipped_count

    with ContextPropagatingThreadPoolExecutor(max_workers=workers) as pool:
        future_map = {
            pool.submit(_score_item, item): (item, bonus_score, matched_rules)
            for item, bonus_score, matched_rules in candidates
        }
        for future in as_completed(future_map):
            item, bonus_score, matched_rules = future_map[future]
            article_id = item.article_id
            try:
                raw_score = future.result()
                final_score: Optional[int] = None
                if raw_score is not None:
                    final_score = raw_score + bonus_score
                score_details = _compose_score_details(raw_score, bonus_score, final_score, matched_rules)
                successes.append((item, raw_score, bonus_score, final_score, score_details))
                rules_info = ",".join(rule["rule_id"] for rule in matched_rules) if matched_rules else "-"
                log_info(
                    WORKER,
                    f"OK {article_id}: raw={raw_score} bonus={bonus_score} final={final_score} rules={rules_info}",
                )
            except Exception as exc:
                failures.append(article_id)
                log_error(WORKER, article_id, exc)

    return successes, failures, excluded_count, bonus_skipped_count


def _prepare_updates(
    successes: List[ScoreSuccess],
    failures: List[str],
    threshold: int
) -> Tuple[List[dict], List[dict]]:
    updates: List[dict] = []
    promotion_payloads: List[dict] = []
    for item, raw_score, bonus_score, final_score, score_details in successes:
        threshold_met = final_score is not None and final_score >= threshold
        status = "scored" if threshold_met else "filtered_out"
        updates.append(
            {
                "article_id": item.article_id,
                "score": final_score,
                "raw_relevance_score": raw_score,
                "keyword_bonus_score": bonus_score,
                "score_details": score_details,
                "status": status,
            }
        )
        if threshold_met:
            promotion_payloads.append(
                {
                    "article_id": item.article_id,
                    "title": item.title,
                    "source": item.source,
                    "publish_time": item.publish_time,
                    "publish_time_iso": item.publish_time_iso,
                    "url": item.url,
                    "content_markdown": item.content,
                    "score": final_score,
                    "raw_relevance_score": raw_score,
                    "keyword_bonus_score": bonus_score,
                    "score_details": score_details,
                    "status": "pending",
                    "keywords": list(item.keywords),
                }
            )

    if failures:
        updates.extend(
            {
                "article_id": article_id,
                "score": None,
                "raw_relevance_score": None,
                "keyword_bonus_score": 0,
                "score_details": {},
                "status": "failed",
            }
            for article_id in failures
        )
        
    return updates, promotion_payloads


def run(
    limit: int = 500,
    *,
    concurrency: Optional[int] = None,
    seen_ids: Optional[set[str]] = None,
) -> int:
    """打分一批待评分的 primary 文章，返回本批写回状态的条数。

    返回值供流水并行编排判断「这一批有没有推进」：成功与失败都会改写
    状态、离开待评分队列，所以都算推进；为 0 表示队列已空。

    ``seen_ids``：流水并行时由编排传入的本轮已处理 id 集合，传入时只处理没见过的行，
    返回值改为本批新取的条数（见 :func:`src.workers.take_unseen`）。
    """
    settings = get_settings()
    adapter = get_adapter()
    threshold = getattr(settings, "score_promotion_threshold", 60)

    with worker_session(WORKER, limit=limit):
        rows = take_unseen(
            adapter.process.fetch_primary_for_scoring(fetch_size_with_seen(limit, seen_ids)),
            seen_ids,
            limit,
            key=lambda row: row.article_id,
        )
        if not rows:
            log_info(WORKER, "No primary articles pending relevance scoring.")
            return 0

        workers = concurrency or settings.default_concurrency or 5
        workers = max(1, workers)
        config = get_business_config()
        bonus_rules = config.score_bonus_rules()
        exclusion_keywords = list(config.score_exclusion_keywords)

        if workers == 1:
            successes, failures, excluded_count, bonus_skipped_count = (
                _process_scores_single_worker(
                    rows,
                    bonus_rules,
                    exclusion_keywords,
                    threshold,
                )
            )
        else:
            successes, failures, excluded_count, bonus_skipped_count = (
                _process_scores_multi_worker(
                    rows,
                    workers,
                    bonus_rules,
                    exclusion_keywords,
                    threshold,
                )
            )

        log_info(
            WORKER,
            f"Skipped {excluded_count + bonus_skipped_count} LLM calls: "
            f"{excluded_count} keyword exclusions, "
            f"{bonus_skipped_count} bonus below threshold.",
        )

        updates, promotion_payloads = _prepare_updates(successes, failures, threshold)

        if updates:
            adapter.process.update_primary_scores(updates)

        if promotion_payloads:
            adapter.news_summaries.upsert_from_primary(promotion_payloads)
            log_info(WORKER, f"Promoted {len(promotion_payloads)} primary articles to news_summaries")

        success_count = len(successes)
        failed_count = len(failures)
        skipped = len(rows) - success_count - failed_count
        log_summary(WORKER, ok=success_count, failed=failed_count, skipped=skipped or None)
        return len(rows) if seen_ids is not None else len(updates)


__all__ = ["run"]
