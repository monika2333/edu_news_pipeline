from __future__ import annotations

from concurrent.futures import as_completed
from dataclasses import dataclass
from typing import Any, Mapping, Optional

from src.adapters.db_postgres_core import get_adapter
from src.adapters.llm_beijing_gate import (
    BeijingGateIndeterminateError,
    call_beijing_gate,
)
from src.adapters.llm_chat import LLMRequestError
from src.adapters.prompt_store import load_active_prompts
from src.business_config import get_business_config
from src.config import get_settings
from src.domain import (
    BeijingGateCandidate,
    determine_candidate_category,
    is_beijing_related,
)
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

WORKER = "geo_classify"


@dataclass(slots=True)
class LocalRoutingStats:
    routed_external: int = 0
    staged_gate: int = 0
    failed: int = 0
    skipped: int = 0


@dataclass(slots=True)
class GateBatchResult:
    confirmed: int = 0
    rerouted: int = 0
    failures: int = 0
    fallbacks: int = 0
    systematic: int = 0
    rate_limited: int = 0
    attempted: int = 0


def _determine_route(
    article: dict[str, Any],
    beijing_keywords: list[str],
) -> tuple[Optional[bool], str]:
    beijing_related: Optional[bool] = None
    if beijing_keywords:
        detection_payload = [
            str(article.get("llm_summary") or "").strip(),
            str(article.get("title") or "").strip(),
            str(article.get("content_markdown") or "").strip(),
        ]
        beijing_related = is_beijing_related(detection_payload, beijing_keywords)

    sentiment = str(article.get("sentiment_label") or "").strip().lower()
    if sentiment not in {"positive", "negative"}:
        raise ValueError(f"Unsupported sentiment label: {sentiment or '<empty>'}")
    if beijing_related is True:
        return True, "pending_beijing_gate"
    return beijing_related, "pending_external_filter"


def _route_locally(
    adapter: Any,
    rows: list[dict[str, Any]],
    beijing_keywords: list[str],
) -> LocalRoutingStats:
    stats = LocalRoutingStats()
    for article in rows:
        article_id = str(article.get("article_id") or "").strip()
        if not article_id:
            stats.skipped += 1
            continue
        try:
            beijing_related, status = _determine_route(article, beijing_keywords)
            adapter.news_summaries.complete_routing(
                article_id,
                beijing_related=beijing_related,
                status=status,
            )
            if status == "pending_beijing_gate":
                stats.staged_gate += 1
            else:
                stats.routed_external += 1
            log_info(WORKER, f"LOCAL {article_id} beijing={beijing_related} -> {status}")
        except Exception as exc:
            stats.failed += 1
            log_error(WORKER, article_id, exc)
    return stats


def _beijing_gate_raw_payload(
    result: Mapping[str, Any],
    raw_text: str,
) -> dict[str, Any]:
    payload = {
        "model_output": raw_text,
        "parsed_is_beijing_related": result.get("is_beijing_related"),
        "parsed_reason": result.get("reason"),
    }
    for field in ("provider", "model", "attempts"):
        value = result.get(field)
        if value is not None:
            payload[field] = value
    return payload


def _beijing_gate_failure_payload(
    exc: Exception,
    *,
    fail_count: int,
    fallback: Optional[str] = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "error": str(exc),
        "fail_count": fail_count,
    }
    if isinstance(exc, BeijingGateIndeterminateError):
        payload.update(exc.diagnostic_payload())
    if isinstance(exc, LLMRequestError):
        payload.update(
            {
                "scope": exc.scope,
                "status_code": exc.status_code,
                "provider_code": exc.provider_code,
                "request_id": exc.request_id,
                "endpoint": exc.endpoint_label,
                "model": exc.model,
            }
        )
    if fallback:
        payload["fallback"] = fallback
    return payload


def _record_article_failure(
    adapter: Any,
    candidate: BeijingGateCandidate,
    exc: LLMRequestError,
    *,
    new_fail_count: int,
    max_failures: int,
) -> None:
    """Count one article-scoped 4xx towards the per-article failure budget.

    The article keeps ``pending_beijing_gate``. Once the budget is exhausted it
    becomes a dead letter for manual handling instead of being silently
    approved as Beijing.
    """

    adapter.process.mark_beijing_gate_failure(
        candidate.article_id,
        fail_count=new_fail_count,
        error=str(exc),
        raw_output=_beijing_gate_failure_payload(exc, fail_count=new_fail_count),
    )
    log_error(WORKER, candidate.article_id, exc)
    if new_fail_count >= max_failures:
        log_info(
            WORKER,
            f"GATE EXHAUSTED {candidate.article_id}: fail_count={new_fail_count} "
            "status=pending_beijing_gate reason=article_request_error",
        )


def _process_beijing_gate(
    adapter: Any,
    candidates: list[BeijingGateCandidate],
    executor: ContextPropagatingThreadPoolExecutor,
    *,
    llm_retries: int,
    max_failures: int,
    prompt_template: Optional[str] = None,
    alert: Optional[SystematicErrorAlert] = None,
) -> GateBatchResult:
    result = GateBatchResult()
    session_alert = alert or SystematicErrorAlert(
        operation="beijing_gate",
        worker=WORKER,
    )
    future_map = {
        executor.submit(
            call_beijing_gate,
            candidate,
            retries=llm_retries,
            prompt_template=prompt_template,
        ): candidate
        for candidate in candidates
    }
    for future in as_completed(future_map):
        candidate = future_map[future]
        try:
            decision = future.result()
            raw_payload = _beijing_gate_raw_payload(
                {
                    "is_beijing_related": decision.is_beijing_related,
                    "reason": decision.reason,
                    "provider": getattr(decision, "provider", None),
                    "model": getattr(decision, "model", None),
                    "attempts": getattr(decision, "attempts", None),
                },
                decision.raw_text,
            )
            if decision.is_beijing_related is True:
                category = determine_candidate_category(True, candidate.sentiment_label)
                adapter.process.complete_beijing_gate(
                    candidate.article_id,
                    status="ready_for_export",
                    is_beijing_related=True,
                    is_beijing_related_llm=True,
                    raw_output=raw_payload,
                    external_importance_status="ready_for_export",
                    reset_external_filter=False,
                    sentiment_label=candidate.sentiment_label,
                    candidate_category=category,
                )
                result.confirmed += 1
                log_info(WORKER, f"GATE {candidate.article_id}: confirmed Beijing")
            elif decision.is_beijing_related is False:
                category = determine_candidate_category(False, candidate.sentiment_label)
                adapter.process.complete_beijing_gate(
                    candidate.article_id,
                    status="pending_external_filter",
                    is_beijing_related=False,
                    is_beijing_related_llm=False,
                    raw_output=raw_payload,
                    external_importance_status="pending_external_filter",
                    reset_external_filter=True,
                    sentiment_label=candidate.sentiment_label,
                    candidate_category=category,
                )
                result.rerouted += 1
                log_info(WORKER, f"GATE {candidate.article_id}: classified outside Beijing")
            else:
                raise RuntimeError("Beijing gate returned indeterminate result")
        except Exception as exc:
            if is_systematic_llm_error(exc):
                # 系统性/额度/配置类错误与文章数据无关：不写失败计数、不走
                # 兜底，文章保持待处理。已提交的其余请求照常处理，本轮
                # 正常结束；告警每轮最多一条。
                result.systematic += 1
                log_error(WORKER, candidate.article_id, exc)
                session_alert.notify(exc)
                continue
            if is_rate_limit_llm_error(exc):
                # 429 限流（请求层已退避重试过）与文章内容无关：不写失败计数，
                # 更不能累计到上限后按「默认北京」放行——那会把京外稿错放进
                # 京内组。文章保持待处理；不逐篇告警，整轮无一成功时由
                # finish_run 提醒一次。
                result.rate_limited += 1
                log_error(WORKER, candidate.article_id, exc)
                session_alert.record_rate_limit(exc)
                continue
            result.failures += 1
            new_fail_count = candidate.beijing_gate_fail_count + 1
            if isinstance(exc, LLMRequestError) and exc.is_article:
                # 单篇文章超限：只计一次文章失败，不按「默认北京」放行。
                _record_article_failure(
                    adapter,
                    candidate,
                    exc,
                    new_fail_count=new_fail_count,
                    max_failures=max_failures,
                )
            elif new_fail_count >= max_failures:
                fallback_is_beijing = (
                    candidate.is_beijing_related
                    if candidate.is_beijing_related is not None
                    else True
                )
                category = determine_candidate_category(
                    fallback_is_beijing,
                    candidate.sentiment_label,
                )
                adapter.process.complete_beijing_gate(
                    candidate.article_id,
                    status="ready_for_export",
                    is_beijing_related=fallback_is_beijing,
                    is_beijing_related_llm=None,
                    raw_output=_beijing_gate_failure_payload(
                        exc,
                        fail_count=new_fail_count,
                        fallback="ready_for_export",
                    ),
                    external_importance_status="ready_for_export",
                    reset_external_filter=False,
                    sentiment_label=candidate.sentiment_label,
                    candidate_category=category,
                )
                result.fallbacks += 1
                log_error(WORKER, candidate.article_id, exc)
                log_info(
                    WORKER,
                    f"GATE FALLBACK {candidate.article_id}: fail_count={new_fail_count}",
                )
            else:
                adapter.process.mark_beijing_gate_failure(
                    candidate.article_id,
                    fail_count=new_fail_count,
                    error=str(exc),
                    raw_output=_beijing_gate_failure_payload(
                        exc,
                        fail_count=new_fail_count,
                    ),
                )
                log_error(WORKER, candidate.article_id, exc)
    return result


def _process_gate_backlog(
    adapter: Any,
    executor: ContextPropagatingThreadPoolExecutor,
    *,
    limit: Optional[int],
    batch_size: int,
    llm_retries: int,
    max_failures: int,
    prompt_template: Optional[str] = None,
    alert: Optional[SystematicErrorAlert] = None,
    attempted_article_ids: Optional[set[str]] = None,
) -> GateBatchResult:
    totals = GateBatchResult()
    session_alert = alert or SystematicErrorAlert(
        operation="beijing_gate",
        worker=WORKER,
    )
    remaining = limit
    # 流水并行时由调用方传入、跨批共享；串行时每次 run 新建。
    attempted = attempted_article_ids if attempted_article_ids is not None else set()
    while remaining is None or remaining > 0:
        fetch_size = batch_size if remaining is None else min(batch_size, remaining)
        # 多取已尝试过的条数，队首卡住的稿件不会挡住后面没尝试过的。
        fetched_candidates = adapter.process.fetch_beijing_gate_candidates(
            fetch_size + len(attempted),
            max_failures=max_failures,
        )
        candidates = take_unseen(
            fetched_candidates,
            attempted,
            fetch_size,
            key=lambda candidate: candidate.article_id,
        )
        if not candidates:
            break
        batch = _process_beijing_gate(
            adapter,
            candidates,
            executor,
            llm_retries=llm_retries,
            max_failures=max_failures,
            prompt_template=prompt_template,
            alert=session_alert,
        )
        totals.confirmed += batch.confirmed
        totals.rerouted += batch.rerouted
        totals.failures += batch.failures
        totals.fallbacks += batch.fallbacks
        totals.systematic += batch.systematic
        totals.rate_limited += batch.rate_limited
        totals.attempted += len(candidates)
        if remaining is not None:
            remaining -= len(candidates)
    return totals


def run(
    limit: int = 500,
    *,
    concurrency: Optional[int] = None,
    seen_ids: Optional[set[str]] = None,
    gate_seen_ids: Optional[set[str]] = None,
) -> int:
    """京内外分流 + 京内二次判定一批，返回本批推进的篇数。

    推进 = 本地分流写回 + 二次判定有结论/兜底/计入失败次数；系统性错误与
    429 文章原样留在待处理，不算推进。

    ``seen_ids`` / ``gate_seen_ids``：流水并行时由编排传入的本轮已处理 id 集合（本地分流、
    二次判定各一份——同一篇本轮先分流再判定是正常的），传入时只处理没见过的行，
    返回值改为本批新取的条数（见 :func:`src.workers.take_unseen`）。
    """
    settings = get_settings()
    adapter = get_adapter()
    limit_value = limit if limit and limit > 0 else None
    if settings.process_limit is not None:
        limit_value = (
            settings.process_limit
            if limit_value is None
            else min(limit_value, settings.process_limit)
        )
    workers = concurrency or settings.default_concurrency or 5
    workers = max(1, workers)
    batch_size = max(1, settings.external_filter_batch_size)
    max_failures = max(1, settings.beijing_gate_max_retries or 1)
    llm_retries = max(1, settings.beijing_gate_max_retries or 1)
    beijing_keywords = get_business_config().beijing_keywords

    with worker_session(WORKER, limit=limit_value):
        prompts = load_active_prompts(adapter)
        route_fetch = limit_value
        if seen_ids is not None and limit_value is not None:
            route_fetch = limit_value + len(seen_ids)
        rows = take_unseen(
            adapter.news_summaries.fetch_pending_routes(route_fetch),
            seen_ids,
            limit_value,
            key=lambda row: str(row.get("article_id") or ""),
        )
        local_stats = _route_locally(adapter, rows, beijing_keywords)
        gate_alert = SystematicErrorAlert(operation="beijing_gate", worker=WORKER)
        with ContextPropagatingThreadPoolExecutor(max_workers=workers) as executor:
            gate = _process_gate_backlog(
                adapter,
                executor,
                limit=limit_value,
                batch_size=batch_size,
                llm_retries=llm_retries,
                max_failures=max_failures,
                prompt_template=prompts["beijing_gate"].content,
                alert=gate_alert,
                attempted_article_ids=gate_seen_ids,
            )
        gate_alert.finish_run(succeeded=gate.confirmed + gate.rerouted)
        confirmed = gate.confirmed
        rerouted = gate.rerouted
        gate_failures = gate.failures
        fallbacks = gate.fallbacks

        systematic = gate.systematic
        rate_limited = gate.rate_limited
        if not rows and not any(
            (confirmed, rerouted, gate_failures, fallbacks, systematic, rate_limited)
        ):
            log_info(WORKER, "No pending geographic classifications found.")
        log_info(
            WORKER,
            "result detail: "
            f"external={local_stats.routed_external} staged_gate={local_stats.staged_gate} "
            f"confirmed={confirmed} rerouted={rerouted} fallbacks={fallbacks} "
            f"systematic={systematic} rate_limited={rate_limited}",
        )
        completed = local_stats.routed_external + confirmed + rerouted + fallbacks
        log_summary(
            WORKER,
            ok=completed,
            failed=local_stats.failed + gate_failures + systematic + rate_limited,
            skipped=local_stats.skipped or None,
        )
        if seen_ids is not None or gate_seen_ids is not None:
            return len(rows) + gate.attempted
        return completed + local_stats.staged_gate + gate_failures


__all__ = ["run"]
