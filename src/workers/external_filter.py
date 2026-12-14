from __future__ import annotations

from concurrent.futures import as_completed
from typing import Any, Mapping, Optional

from src.adapters.db_postgres_core import get_adapter
from src.adapters.external_filter_model import (
    call_external_filter_model,
    parse_external_filter_score,
    prompt_key_for_category,
)
from src.adapters.prompt_store import load_active_prompts
from src.config import get_settings
from src.domain import ExternalFilterCandidate
from src.domain.prompt import PromptTemplate
from src.workers import (
    ContextPropagatingThreadPoolExecutor,
    log_error,
    log_info,
    log_summary,
    take_unseen,
    worker_session,
)
from src.workers.llm_failures import (
    SystematicErrorAlert,
    is_rate_limit_llm_error,
    is_systematic_llm_error,
)

WORKER = "external_filter"


def _should_pass(score: Optional[int], threshold: int) -> bool:
    return score is not None and score >= threshold


def _score_candidate(
    candidate: ExternalFilterCandidate,
    *,
    retries: int,
    thresholds: Mapping[str, int],
    prompt: PromptTemplate,
) -> tuple[int, str, bool, str, str, str]:
    category = candidate.candidate_category
    prompt_key = prompt.key
    prompt_version = prompt.version
    base_category = (category.split("_", 1)[0] if category else "").strip().lower()
    if base_category not in {"internal", "external"}:
        base_category = "external"
    threshold = (
        thresholds.get(category)
        or thresholds.get(base_category)
        or thresholds.get("external")
        or 0
    )
    raw_output = call_external_filter_model(
        candidate,
        category=category,
        retries=retries,
        prompt_template=prompt.content,
    )
    score_value = parse_external_filter_score(raw_output)
    if score_value is None:
        raise RuntimeError("Model did not return a numeric score")
    passed = _should_pass(score_value, threshold)
    return score_value, raw_output, passed, category, prompt_key, prompt_version


def _process_external_filter_batch(
    adapter: Any,
    candidates: list[ExternalFilterCandidate],
    executor: ContextPropagatingThreadPoolExecutor,
    thresholds: Mapping[str, int],
    max_retries: int,
    remaining_limit: Optional[int],
    prompts: Mapping[str, PromptTemplate],
    alert: Optional[SystematicErrorAlert] = None,
    requeued_ids: Optional[list[str]] = None,
) -> tuple[int, int, int]:
    processed = 0
    failed = 0
    filter_ready = 0
    session_alert = alert or SystematicErrorAlert(
        operation="external_filter",
        worker=WORKER,
    )
    future_map = {
        executor.submit(
            _score_candidate,
            candidate,
            retries=max_retries,
            thresholds=thresholds,
            prompt=prompts[prompt_key_for_category(candidate.candidate_category)],
        ): candidate
        for candidate in candidates
    }

    for future in as_completed(future_map):
        candidate = future_map[future]
        if remaining_limit is not None and processed >= remaining_limit:
            future.cancel()
            continue
        try:
            score, raw, passed, category, prompt_key, prompt_version = future.result()
            adapter.complete_external_filter(
                candidate.article_id,
                passed=passed,
                score=score,
                raw_output=raw,
                category=category,
                prompt_key=prompt_key,
                prompt_version=prompt_version,
            )
            state = "ready_for_export" if passed else "external_filtered"
            log_info(WORKER, f"{category.upper()} OK {candidate.article_id}: score={score} -> {state}")
            if passed:
                filter_ready += 1
            processed += 1
        except Exception as exc:
            failed += 1
            if is_systematic_llm_error(exc):
                # 系统性/额度/配置类错误与文章数据无关：不增加失败计数，
                # 不触发 external_filtered 淘汰，文章保持待处理。其余请求
                # 照常处理，本步骤正常结束。
                log_error(
                    WORKER,
                    f"{candidate.candidate_category.upper()} {candidate.article_id}",
                    exc,
                )
                session_alert.notify(exc)
                if requeued_ids is not None:
                    requeued_ids.append(candidate.article_id)
                continue
            if is_rate_limit_llm_error(exc):
                # 429 限流是接入点侧的瞬时负载问题，与文章内容无关：同样不占
                # 文章的失败名额——否则一波限流就会把稿件误标 external_filtered
                # （分数 NULL、不再导出）。文章保持待处理，下一轮自动重试。
                # 不逐篇告警（零星限流几乎每轮都有）；只有整轮无一成功时由
                # finish_run 发一条，防止持续限流时静默卡住。
                log_error(
                    WORKER,
                    f"{candidate.candidate_category.upper()} {candidate.article_id}",
                    exc,
                )
                session_alert.record_rate_limit(exc)
                if requeued_ids is not None:
                    requeued_ids.append(candidate.article_id)
                continue
            new_fail_count = candidate.external_filter_fail_count + 1
            adapter.process.mark_external_filter_failure(
                candidate.article_id,
                fail_count=new_fail_count,
                final_failure=new_fail_count >= max_retries,
                error=str(exc),
            )
            log_error(WORKER, f"{candidate.candidate_category.upper()} {candidate.article_id}", exc)
    return processed, failed, filter_ready


def run(
    limit: Optional[int] = None,
    concurrency: Optional[int] = None,
    *,
    seen_ids: Optional[set[str]] = None,
) -> int:
    """京外/京内重要性过滤，返回本批推进的篇数。

    推进 = 有结论的 + 计入失败次数的失败；系统性错误与 429 留在待处理的不算。

    ``seen_ids``：流水并行时由编排传入的本轮已处理 id 集合（替代本函数内的单次去重），
    传入时返回值改为本批新取的条数（见 :func:`src.workers.take_unseen`）。
    """
    settings = get_settings()
    adapter = get_adapter()
    batch_size = settings.external_filter_batch_size
    remaining = None if limit is None else max(limit, 0)
    total_processed = 0
    total_failed = 0
    filter_ready = 0
    max_retries = settings.external_filter_max_retries
    thresholds: Mapping[str, int] = {
        "external": settings.external_filter_threshold,
        "external_positive": settings.external_filter_threshold,
        "external_negative": settings.external_filter_negative_threshold,
        "internal": settings.internal_filter_threshold,
        "internal_positive": settings.internal_filter_threshold,
        "internal_negative": settings.internal_filter_negative_threshold,
    }
    workers = max(1, concurrency or settings.default_concurrency or 5)
    # 本轮只解析一次：同一篇文章的内容和 prompt_version 必须来自同一份模板。
    prompts = load_active_prompts(adapter)

    with worker_session(WORKER, limit=limit):
        attempted_article_ids: set[str] = seen_ids if seen_ids is not None else set()
        taken = 0
        requeued_ids: list[str] = []
        alert = SystematicErrorAlert(operation="external_filter", worker=WORKER)
        with ContextPropagatingThreadPoolExecutor(max_workers=workers) as executor:
            while True:
                fetch_size = batch_size
                if remaining is not None:
                    if remaining <= 0:
                        break
                    fetch_size = min(fetch_size, remaining)
                # 多取已尝试过的条数，队首卡住的稿件不会挡住后面没尝试过的。
                fetched_candidates = (
                    adapter.process.fetch_external_filter_candidates(
                        fetch_size + len(attempted_article_ids),
                        max_failures=max_retries,
                    )
                )
                # 系统性错误不再增加失败计数，候选会一直被重新取回；同轮
                # 去重保证每篇最多请求一次，也保证本轮一定结束。
                candidates = take_unseen(
                    fetched_candidates,
                    attempted_article_ids,
                    fetch_size,
                    key=lambda candidate: candidate.article_id,
                )
                if not candidates:
                    if total_processed + total_failed == 0:
                        log_info(WORKER, "No pending importance filter candidates.")
                    break
                taken += len(candidates)

                processed, failed, ready_count = _process_external_filter_batch(
                    adapter,
                    candidates,
                    executor,
                    thresholds,
                    max_retries,
                    remaining,
                    prompts,
                    alert=alert,
                    requeued_ids=requeued_ids,
                )
                total_processed += processed
                total_failed += failed
                filter_ready += ready_count
                if remaining is not None:
                    remaining -= processed
                if processed == 0 and failed == 0:
                    break

        alert.finish_run(succeeded=total_processed)
        log_info(WORKER, f"Promoted {filter_ready} articles to ready_for_export")
        log_summary(WORKER, ok=total_processed, failed=total_failed)
        if seen_ids is not None:
            return taken
        return total_processed + total_failed - len(requeued_ids)


__all__ = ["run"]
