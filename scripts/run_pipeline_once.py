from __future__ import annotations

import argparse
import json
import sys
import traceback
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from src.adapters.db_postgres_core import get_adapter
from src.config import get_settings
from src.business_config import (
    business_config_context,
    get_business_config,
    load_business_config,
    warn_legacy_config,
)
from src.workers.crawl_sources import run as run_crawl
from src.workers.enrich_summary import run as run_enrich_summary
from src.workers.external_filter import run as run_external_filter
from src.workers.geo_classify import run as run_geo_classify
from src.workers.hash_primary import run as run_hash_primary
from src.workers.pipeline_streaming import StreamStage, run_streaming_stages
from src.workers.score import run as run_score
from src.workers.submission_dedup import StreamingDedup
from src.workers.submission_dedup import run as run_submission_dedup
from src.workers.summarize import run as run_summarize

StepHandler = Callable[[], Optional[Dict[str, Any]]]
DEFAULT_PIPELINE: Sequence[str] = (
    "crawl",
    "hash-primary",
    "score",
    "summarize",
    "enrich-summary",
    "geo-classify",
    "external-filter",
    "submission-dedup",
)


@dataclass
class StepResult:
    name: str
    status: str
    started_at: datetime
    finished_at: datetime
    error: Optional[str] = None

    @property
    def duration_seconds(self) -> float:
        return (self.finished_at - self.started_at).total_seconds()

    def to_dict(self) -> Dict[str, object]:
        return {
            "name": self.name,
            "status": self.status,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat(),
            "duration_seconds": self.duration_seconds,
            "error": self.error,
        }


@dataclass
class PipelineRunResult:
    run_id: str
    started_at: datetime
    finished_at: Optional[datetime] = None
    status: str = "running"
    steps: List[StepResult] = field(default_factory=list)
    artifacts: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, object]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "steps": [step.to_dict() for step in self.steps],
            "artifacts": dict(self.artifacts),
        }


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _truncate(value: Optional[str], limit: int) -> Optional[str]:
    if value is None:
        return None
    if len(value) <= limit:
        return value
    return value[: limit - 3] + "..."


def _maybe_get_adapter(enable: bool, provided: Optional[Any]) -> Optional[Any]:
    if not enable:
        return None
    if provided is not None:
        return provided
    try:
        return get_adapter()
    except Exception as exc:  # pragma: no cover - metadata failures should not break runs
        print(f"[pipeline] warning: metadata adapter unavailable: {exc}", file=sys.stderr)
        return None


def _record_run_start(
    adapter: Optional[Any],
    *,
    run_id: str,
    plan: Sequence[str],
    trigger_source: Optional[str],
    started_at: datetime,
    config_snapshot: Mapping[str, Any],
) -> None:
    if adapter is None:
        return
    try:
        adapter.process.record_pipeline_run_start(
            run_id=run_id,
            started_at=started_at,
            plan=plan,
            trigger_source=trigger_source,
            config_snapshot=config_snapshot,
        )
    except Exception as exc:  # pragma: no cover - defensive logging
        print(f"[pipeline] warning: failed to record run start: {exc}", file=sys.stderr)


def _record_run_step(
    adapter: Optional[Any],
    *,
    run_id: str,
    order_index: int,
    step: StepResult,
) -> None:
    if adapter is None:
        return
    try:
        adapter.process.record_pipeline_run_step(
            run_id=run_id,
            order_index=order_index,
            step_name=step.name,
            status=step.status,
            started_at=step.started_at,
            finished_at=step.finished_at,
            duration_seconds=step.duration_seconds,
            error=_truncate(step.error, 4000),
        )
    except Exception as exc:  # pragma: no cover - defensive logging
        print(f"[pipeline] warning: failed to record step '{step.name}': {exc}", file=sys.stderr)


def _record_run_finish(
    adapter: Optional[Any],
    *,
    run_id: str,
    status: str,
    finished_at: datetime,
    steps_completed: int,
    artifacts: Dict[str, Any],
    error_summary: Optional[str],
) -> None:
    if adapter is None:
        return
    try:
        adapter.process.finalize_pipeline_run(
            run_id=run_id,
            status=status,
            finished_at=finished_at,
            steps_completed=steps_completed,
            artifacts=artifacts,
            error_summary=_truncate(error_summary, 1024),
        )
    except Exception as exc:  # pragma: no cover - defensive logging
        print(f"[pipeline] warning: failed to finalize run: {exc}", file=sys.stderr)


def _run_crawl_step() -> Dict[str, Any]:
    failed_sources = run_crawl(sources=get_business_config().crawl_sources)
    if not failed_sources:
        return {}
    return {"crawl_failed_sources": ",".join(failed_sources)}


def _run_crawl_epapers_step() -> Dict[str, Any]:
    """抓取本轮启用的电子报（日报/周报电子版）。

    只做抓取：评分、摘要等后续处理统一留给每小时主流水线，避免两个进程
    同时跑处理步骤（处理按状态取待处理行，没有行级认领，会重复调模型、
    并发写同一行）。电子报全部关闭是合法状态，此时直接跳过——不能把空列表
    或 None 传给 run_crawl：前者被 normalize_source_list 拒绝，后者会退回
    每小时来源。
    """

    sources = list(get_business_config().epaper_sources)
    if not sources:
        print("[pipeline] 无启用的电子报，跳过 crawl-epapers", file=sys.stderr)
        return {}
    failed_sources = run_crawl(sources=sources)
    if not failed_sources:
        return {}
    return {"crawl_failed_sources": ",".join(failed_sources)}


def _run_hash_primary_step() -> Dict[str, str]:
    run_hash_primary()
    return {}


def _run_summarize_step() -> Dict[str, str]:
    run_summarize()
    return {}


def _run_enrich_summary_step() -> Dict[str, str]:
    run_enrich_summary()
    return {}


def _run_geo_classify_step() -> Dict[str, str]:
    run_geo_classify()
    return {}


def _run_score_step() -> Dict[str, str]:
    run_score()
    return {}


def _run_external_filter_step() -> Dict[str, str]:
    run_external_filter()
    return {}


def _run_submission_dedup_step() -> Dict[str, str]:
    result = run_submission_dedup()
    return {
        "submission_dedup_matches": str(result["matches"]),
    }


STEP_REGISTRY: Dict[str, StepHandler] = {
    "crawl": _run_crawl_step,
    "crawl-epapers": _run_crawl_epapers_step,
    "hash-primary": _run_hash_primary_step,
    "summarize": _run_summarize_step,
    "enrich-summary": _run_enrich_summary_step,
    "geo-classify": _run_geo_classify_step,
    "score": _run_score_step,
    "external-filter": _run_external_filter_step,
    "submission-dedup": _run_submission_dedup_step,
}


# 可以流水并行的处理步骤：按状态取待处理行、逐批写库。计划里连续出现两个
# 及以上时，它们同时启动、逐批向下游传递（见 src/workers/pipeline_streaming.py）。
# crawl 仍在最前面串行。每次编排为每步新建一份「本轮已处理 id」
# 集合传给 worker：同一条一轮里最多处理一次，失败/限流留在待处理的行不会被
# 每批反复取回，步骤必定收工。hash-primary 不调模型、单批便宜，批量至少 200。
HASH_PRIMARY_MIN_BATCH = 200


def _hash_primary_stage(size: int) -> StreamStage:
    seen: set[str] = set()
    return StreamStage(
        "hash-primary",
        lambda n: run_hash_primary(limit=n, seen_ids=seen),
        batch_size=max(size, HASH_PRIMARY_MIN_BATCH),
        label="去重",
    )


def _score_stage(_size: int) -> StreamStage:
    seen: set[str] = set()
    return StreamStage("score", lambda n: run_score(limit=n, seen_ids=seen), label="打分")


def _summarize_stage(_size: int) -> StreamStage:
    seen: set[str] = set()
    return StreamStage(
        "summarize", lambda n: run_summarize(limit=n, seen_ids=seen), label="摘要"
    )


def _enrich_summary_stage(_size: int) -> StreamStage:
    seen: set[str] = set()
    return StreamStage(
        "enrich-summary",
        lambda n: run_enrich_summary(limit=n, seen_ids=seen),
        label="补全摘要",
    )


def _geo_classify_stage(_size: int) -> StreamStage:
    route_seen: set[str] = set()
    gate_seen: set[str] = set()
    return StreamStage(
        "geo-classify",
        lambda n: run_geo_classify(limit=n, seen_ids=route_seen, gate_seen_ids=gate_seen),
        label="京内外判定",
    )


def _external_filter_stage(_size: int) -> StreamStage:
    seen: set[str] = set()
    return StreamStage(
        "external-filter",
        lambda n: run_external_filter(limit=n, seen_ids=seen),
        label="重要性过滤",
    )


def _submission_dedup_stage(_size: int) -> StreamStage:
    dedup = StreamingDedup()
    return StreamStage(
        "submission-dedup",
        dedup.run_batch,
        label="报送查重",
        artifacts=lambda: {"submission_dedup_matches": str(dedup.matches)},
    )


STREAMABLE_STEPS: Dict[str, Callable[[int], StreamStage]] = {
    "hash-primary": _hash_primary_stage,
    "score": _score_stage,
    "summarize": _summarize_stage,
    "enrich-summary": _enrich_summary_stage,
    "geo-classify": _geo_classify_stage,
    "external-filter": _external_filter_stage,
    "submission-dedup": _submission_dedup_stage,
}


def _streaming_group_length(plan: Sequence[str], start: int) -> int:
    """从 ``start`` 起连续可流水并行的步骤数；不足 2 个时返回 0（按串行跑）。"""
    end = start
    while end < len(plan) and plan[end] in STREAMABLE_STEPS:
        end += 1
    length = end - start
    return length if length >= 2 else 0


def _run_streaming_group(names: Sequence[str]) -> tuple[List[StepResult], Dict[str, Any]]:
    settings = get_settings()
    batch_size = settings.pipeline_stream_batch_size
    stages = [STREAMABLE_STEPS[name](batch_size) for name in names]
    outcomes = run_streaming_stages(
        stages,
        batch_size=batch_size,
        poll_seconds=settings.pipeline_stream_poll_seconds,
        progress_seconds=settings.pipeline_stream_progress_seconds,
    )
    artifacts: Dict[str, Any] = {}
    for stage in stages:
        if stage.artifacts is not None:
            artifacts.update(stage.artifacts())
    results = [
        StepResult(
            name=outcome.name,
            status="success" if outcome.succeeded else "failed",
            started_at=outcome.started_at,
            finished_at=outcome.finished_at,
            error=outcome.error,
        )
        for outcome in outcomes
    ]
    return results, artifacts


def _run_single_step(name: str) -> tuple[StepResult, Dict[str, Any]]:
    handler = STEP_REGISTRY[name]
    step_started = _utcnow()
    error_text: Optional[str] = None
    artifacts: Dict[str, Any] = {}
    try:
        handler_result = handler()
        if handler_result:
            artifacts.update(handler_result)
        status = "success"
    except Exception as exc:  # pragma: no cover - defensive logging for manual runs
        status = "failed"
        error_text = "".join(traceback.format_exception(exc)).rstrip()
    step_result = StepResult(
        name=name,
        status=status,
        started_at=step_started,
        finished_at=_utcnow(),
        error=error_text,
    )
    return step_result, artifacts


def run_pipeline_once(
    steps: Optional[Sequence[str]] = None,
    *,
    continue_on_error: bool = False,
    trigger_source: Optional[str] = None,
    record_metadata: bool = True,
    adapter: Optional[Any] = None,
    sources: Optional[Sequence[str]] = None,
) -> PipelineRunResult:
    plan = list(steps) if steps is not None else list(DEFAULT_PIPELINE)
    unknown = [name for name in plan if name not in STEP_REGISTRY]
    if unknown:
        raise ValueError(f"Unknown pipeline step(s): {', '.join(unknown)}")

    trigger = trigger_source or "manual-cli"
    warn_legacy_config()
    config_adapter = adapter or get_adapter()
    business_config = load_business_config(config_adapter)
    if sources is not None:
        business_config = business_config.with_crawl_sources(sources)
    result = PipelineRunResult(run_id=uuid.uuid4().hex, started_at=_utcnow())
    metadata_adapter = _maybe_get_adapter(record_metadata, config_adapter)
    _record_run_start(
        metadata_adapter,
        run_id=result.run_id,
        plan=plan,
        trigger_source=trigger,
        started_at=result.started_at,
        config_snapshot=business_config.snapshot(),
    )

    had_failure = False
    error_summary: Optional[str] = None

    with business_config_context(business_config):
        position = 0
        while position < len(plan):
            group_length = _streaming_group_length(plan, position)
            if group_length:
                step_results, step_artifacts = _run_streaming_group(
                    plan[position : position + group_length]
                )
            else:
                single_result, step_artifacts = _run_single_step(plan[position])
                step_results = [single_result]

            group_failed = False
            for offset, step_result in enumerate(step_results):
                result.steps.append(step_result)
                _record_run_step(
                    metadata_adapter,
                    run_id=result.run_id,
                    order_index=position + offset + 1,
                    step=step_result,
                )
                if step_result.status != "success":
                    group_failed = True
                    had_failure = True
                    if not error_summary:
                        first_line = (
                            step_result.error.splitlines()[0].strip()
                            if step_result.error
                            else ""
                        )
                        error_summary = first_line or f"{step_result.name} step failed"
            if step_artifacts:
                result.artifacts.update(step_artifacts)
            position += len(step_results)

            if group_failed and not continue_on_error:
                break

    result.finished_at = (
        max(step.finished_at for step in result.steps) if result.steps else result.started_at
    )

    if not had_failure:
        result.status = "success"
    elif continue_on_error and len(result.steps) == len(plan):
        result.status = "partial"
    else:
        result.status = "failed"

    _record_run_finish(
        metadata_adapter,
        run_id=result.run_id,
        status=result.status,
        finished_at=result.finished_at or result.started_at,
        steps_completed=len(result.steps),
        artifacts=result.artifacts,
        error_summary=error_summary,
    )

    return result


def _format_plan(steps: Sequence[str], skip: Sequence[str]) -> List[str]:
    plan = list(steps)
    if skip:
        skip_set = set(skip)
        plan = [step for step in plan if step not in skip_set]
    return plan


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the edu news pipeline once.")
    parser.add_argument(
        "--sources",
        type=str,
        default=None,
        help="One-run comma-separated crawl-source override.",
    )
    parser.add_argument(
        "--steps",
        nargs="+",
        choices=list(STEP_REGISTRY.keys()),
        help=(
            "Explicit step order to run (default: crawl hash-primary score summarize "
            "enrich-summary geo-classify external-filter submission-dedup)"
        ),
    )
    parser.add_argument(
        "--skip",
        nargs="+",
        choices=list(STEP_REGISTRY.keys()),
        default=[],
        help="Steps to skip from the selected plan.",
    )
    parser.add_argument(
        "--continue-on-error",
        action="store_true",
        help="Attempt remaining steps even if a step fails.",
    )
    parser.add_argument(
        "--trigger-source",
        type=str,
        default="manual-cli",
        help="Label describing who triggered the run (stored with metadata).",
    )
    parser.add_argument(
        "--no-metadata",
        action="store_true",
        help="Skip database metadata recording.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    return parser.parse_args(argv)


def _print_human_summary(result: PipelineRunResult) -> None:
    print(f"run_id: {result.run_id}")
    print(f"status: {result.status}")
    print(f"started_at: {result.started_at.isoformat()}")
    finished = result.finished_at.isoformat() if result.finished_at else "-"
    print(f"finished_at: {finished}")
    # 每步耗时与产物已在流水并行汇总里打过，这里只补失败步骤的错误
    # （2026-12-14 用户嫌重复）。完整信息仍写进运行记录与 --json 输出。
    for step in result.steps:
        if step.status == "success":
            continue
        duration = f"{step.duration_seconds:.2f}s"
        print(f"step {step.name}: {step.status} ({duration})")
        if step.error:
            print("  error: " + step.error.replace("\n", " | "))


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    selected_steps = args.steps or list(DEFAULT_PIPELINE)
    plan = _format_plan(selected_steps, args.skip)
    result = run_pipeline_once(
        plan,
        continue_on_error=args.continue_on_error,
        trigger_source=args.trigger_source,
        record_metadata=not args.no_metadata,
        sources=(
            [item.strip() for item in args.sources.split(",") if item.strip()]
            if args.sources
            else None
        ),
    )

    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        _print_human_summary(result)

    return 0 if result.status == "success" else 1


if __name__ == "__main__":
    sys.exit(main())
def _run_hash_primary_step() -> Dict[str, str]:
    run_hash_primary()
    return {}
